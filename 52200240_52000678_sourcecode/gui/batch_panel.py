"""Dataset controls; queue polling and all widgets live on the Tk thread."""

from collections import Counter
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
import os
from queue import Queue, Empty, Full
from threading import Event
import tkinter as tk
from tkinter import ttk, filedialog
from tkinter.font import Font

from experiments.batch_runner import scan_directory, batch_config, planned_counts
from experiments.experiment_config import default_config
from services.robustness import ATTACK_LABELS, PARAMETER_HELP

SUMMARY_COLUMNS = [
    ('method', 'Phương pháp'), ('payload_bytes', 'Payload (byte)'), ('attack', 'Tác động'),
    ('attack_parameter', 'Tham số'), ('eligible_images', 'Ảnh trong tập'),
    ('success_cases', 'Lượt đúng / tổng'), ('image_success_mean', 'Tỷ lệ đúng'),
    ('image_ber_mean', 'BER TB'), ('ber_na_cases', 'BER NA'),
]
ALL = 'Tất cả'
COMMON_SCOPE = 'Ảnh cả PVD và DWT khôi phục đúng'
ALL_SCOPE = 'Ảnh theo từng phương pháp'
MISSING = 'Thiếu dữ liệu'


def _bind_parameter_hint(entry, text):
    timer = tip = None

    def show():
        nonlocal timer, tip
        timer = None
        if not entry.winfo_viewable():
            return
        tip = tk.Toplevel(entry)
        tip.overrideredirect(True)
        x = entry.winfo_rootx()
        y = entry.winfo_rooty() + entry.winfo_height() + 4
        tip.geometry(f'+{x}+{y}')
        tk.Label(tip, text=text, background='#fff7df', foreground='#1d2939',
                 relief='solid', borderwidth=1, padx=7, pady=4).pack()

    def hide(event):
        nonlocal timer, tip
        if timer is not None:
            entry.after_cancel(timer)
            timer = None
        if tip is not None:
            tip.destroy()
            tip = None

    def schedule(event):
        nonlocal timer
        hide(event)
        timer = entry.after(400, show)

    entry.bind('<Enter>', schedule)
    for sequence in ('<Leave>', '<ButtonPress>', '<Unmap>', '<Destroy>'):
        entry.bind(sequence, hide)


def numeric_key(value):
    try:
        number = Decimal(str(value))
        if number.is_finite():
            return (0, number)
    except InvalidOperation:
        pass
    return (1, str(value))


def summary_sort_key(row):
    try:
        parameters = json.loads(row.get('attack_parameter', '{}'))
        levels = tuple((key, numeric_key(value)) for key, value in sorted(parameters.items()))
    except (ValueError, AttributeError):
        levels = (('', numeric_key(row.get('attack_parameter', ''))),)
    attacks = list(ATTACK_LABELS)
    name = row.get('attack', '')
    return (numeric_key(row.get('payload_bytes')), attacks.index(name) if name in attacks else len(attacks),
            name, levels, {'PVD': 0, 'DWT': 1}.get(row.get('method'), 2))


def display_number(value, percent=False):
    if value is None or value == 'NA':
        return 'NA'
    if value == MISSING:
        return MISSING
    if percent:
        return f'{value * 100:.2f}%'
    return f'{value:.6f}' if isinstance(value, float) else str(value)


def parameter_text(raw):
    if raw is None:
        return MISSING
    try:
        parameters = json.loads(raw)
        return ', '.join(f'{k}={v}' for k, v in parameters.items()) or '—'
    except (ValueError, AttributeError):
        return str(raw)


def count_fraction(numerator, denominator):
    if type(numerator) is int and type(denominator) is int:
        return f'{numerator}/{denominator}'
    return MISSING


def completed_caption(result):
    """Summarize each image, method and payload configuration once."""
    counts = result.get('counts', {})
    images, embeddings = counts.get('images'), counts.get('embeddings')
    baselines = result.get('baselines')
    unknown = 'Đã chạy xong. Chưa đủ dữ liệu để đếm các cấu hình trước tác động.'
    known = {'valid', 'capacity', 'embed_io_error', 'mismatch'}
    if (type(images) is not int or images <= 0 or type(embeddings) is not int
            or embeddings <= 0 or embeddings % images or not isinstance(baselines, list)
            or len(baselines) != embeddings):
        return unknown
    groups, configurations = {}, set()
    for base in baselines:
        image_id = base.get('image_id')
        method, payload = base.get('method'), base.get('payload_bytes')
        status = base.get('baseline_status')
        if (type(image_id) is not int or not 0 <= image_id < images
                or method not in ('PVD', 'DWT') or type(payload) is not int
                or status not in known):
            return unknown
        key = (image_id, method, payload)
        if key in configurations:
            return unknown
        configurations.add(key)
        groups.setdefault(image_id, []).append(base)
    expected = embeddings // images
    expected_configs = {(b['method'], b['payload_bytes']) for b in baselines}
    if (len(groups) != images or len(expected_configs) != expected
            or any(len(group) != expected for group in groups.values())):
        return unknown
    totals = Counter(b['baseline_status'] for b in baselines)
    caption = (f'Đã chạy xong · {images} ảnh, {embeddings} cấu hình ảnh × phương pháp × tải nhúng\n'
               f'Trước tác động · {totals["valid"]} đúng · {totals["mismatch"]} sai')
    for status, label in [('capacity', 'thiếu dung lượng'), ('embed_io_error', 'lỗi xử lý ảnh hoặc nhúng')]:
        if totals[status]:
            caption += f' · {totals[status]} {label}'
    return caption


def integer_list(text):
    values = [int(v.strip()) for v in text.replace(';', ',').split(',') if v.strip()]
    if not values or any(v < 0 for v in values):
        raise ValueError('Nhập danh sách số nguyên không âm, cách nhau bằng dấu phẩy.')
    return list(dict.fromkeys(values))


class BatchPanel(ttk.Frame):
    def __init__(self, parent, compare):
        super().__init__(parent)
        self.compare, self.app = compare, compare.app
        self.version = 0
        self.entries, self.result = [], None
        self.cancel_event = None
        self.active = False
        self.row_data = {}
        self.columnconfigure(0, weight=1)
        self.rowconfigure(6, weight=1)
        style = ttk.Style(self)
        style.configure('Batch.TButton', padding=(8, 4))
        style.configure('Batch.Treeview', rowheight=28, background='white', fieldbackground='white',
                        foreground='#1d2939')
        style.configure('Batch.Treeview.Heading', background='#e8eff2', foreground='#1d2939',
                        font=('Segoe UI', 10, 'bold'), padding=(5, 5))
        style.map('Batch.Treeview', background=[('selected', '#176b78')],
                  foreground=[('selected', 'white')])
        style.configure('Batch.Horizontal.TProgressbar', background='#176b78', troughcolor='#e4e7ec',
                        bordercolor='#c8d2d8', lightcolor='#176b78', darkcolor='#176b78')
        self.top_actions = ttk.Frame(self)
        self.top_actions.grid(row=1, column=0, sticky='ew', pady=(0, 4))
        self.toggle_button = ttk.Button(self.top_actions, text='Cấu hình nâng cao ▾',
                                        command=self.toggle_config, style='Batch.TButton')
        self.config_container = ttk.Frame(self)
        self.config_container.grid(row=2, column=0, sticky='ew')
        self.config_container.grid_propagate(False)
        self.config_container.columnconfigure(0, weight=1)
        self.config_container.rowconfigure(0, weight=1)
        self.config_canvas = tk.Canvas(self.config_container, background='#f4f6f8', highlightthickness=0)
        self.config_canvas.grid(row=0, column=0, sticky='nsew')
        self.config_scroll = ttk.Scrollbar(self.config_container, command=self.config_canvas.yview)
        self.config_scroll.grid(row=0, column=1, sticky='ns')
        cfg = ttk.Frame(self.config_canvas)
        self.config_content = cfg
        config_window = self.config_canvas.create_window((0, 0), window=cfg, anchor='nw')
        self.config_canvas.configure(yscrollcommand=self.config_scroll.set)
        cfg.bind('<Configure>', self.fit_config)
        self.config_canvas.bind('<Configure>', lambda e: self.config_canvas.itemconfigure(config_window, width=e.width))
        self.source = tk.StringVar()
        config = default_config()
        self.payloads = tk.StringVar(value='128, 512, 1024, 1500')
        self.seeds = tk.StringVar(value=', '.join(str(s) for s in range(config['seed'], config['seed'] + 5)))
        source_row = ttk.Frame(self)
        source_row.grid(row=0, column=0, sticky='ew', pady=(0, 4))
        ttk.Button(source_row, text='Chọn thư mục ảnh', command=self.choose_source).pack(side='left')
        ttk.Entry(source_row, textvariable=self.source).pack(side='left', fill='x', expand=True, padx=(6, 0))
        self.attacks = {}
        grid = ttk.Frame(cfg)
        grid.pack(anchor='w', pady=(2, 4))
        attack_labels = [(name, label) for name, label in ATTACK_LABELS.items() if name != 'none']
        rows_per_column = (len(attack_labels) + 1) // 2
        for index, (name, label) in enumerate(attack_labels):
            levels = [a['parameters'] for a in config['attacks'] if a['name'] == name]
            key = next(iter(levels[0]))
            enabled = tk.BooleanVar(value=True)
            values = tk.StringVar(value=', '.join(str(l[key]) for l in levels))
            group, row = divmod(index, rows_per_column)
            column = group * 2
            ttk.Checkbutton(grid, text=label, variable=enabled).grid(row=row, column=column, sticky='w', pady=1)
            entry = ttk.Entry(grid, textvariable=values, width=13)
            entry.grid(row=row, column=column + 1, padx=(6, 20 if group == 0 else 0))
            _bind_parameter_hint(entry, PARAMETER_HELP[key])
            self.attacks[name] = (key, enabled, values)
        inputs = ttk.Frame(cfg)
        inputs.pack(anchor='w', pady=2)
        for title, variable, width in [('Payload (byte)', self.payloads, 22), ('Danh sách seed', self.seeds, 48)]:
            ttk.Label(inputs, text=title).pack(side='left', padx=(0, 6))
            ttk.Entry(inputs, textvariable=variable, width=width).pack(side='left', padx=(0, 16))
        ttk.Label(cfg, text='Các giá trị cách nhau bằng dấu phẩy. Luôn có mẫu không tác động.').pack(anchor='w')
        self.plan = ttk.Label(cfg, wraplength=850)
        actions = self.top_actions
        self.run_button = ttk.Button(actions, text='Chạy thử nghiệm', command=self.start, style='Batch.TButton')
        self.run_button.pack(side='left')
        self.cancel_button = ttk.Button(actions, text='Hủy', command=self.cancel, state='disabled', style='Batch.TButton')
        self.cancel_button.pack(side='left', padx=(8, 0))
        self.progress = ttk.Progressbar(actions, style='Batch.Horizontal.TProgressbar', mode='determinate')
        self.progress.pack(side='left', fill='x', expand=True, padx=(12, 0))
        self.toggle_button.pack(side='left', padx=(8, 0))
        self.progress_text = ttk.Label(self, wraplength=850)
        self.progress_text.grid(row=3, column=0, sticky='ew')
        self.progress_text.grid_remove()
        self.filter_method = tk.StringVar(value=ALL)
        self.filter_payload = tk.StringVar(value=ALL)
        self.filter_attack = tk.StringVar(value=ATTACK_LABELS['none'])
        self.filter_scope = tk.StringVar(value=ALL_SCOPE)
        filters = ttk.Frame(self)
        filters.grid(row=4, column=0, sticky='ew', pady=(6, 3))
        self.filters = {}
        for key, label, variable, values, width in [
            ('method', 'Phương pháp', self.filter_method, [ALL, 'PVD', 'DWT'], 8),
            ('payload', 'Tải nhúng', self.filter_payload, [ALL], 8),
            ('attack', 'Tác động', self.filter_attack, [ALL, ATTACK_LABELS['none']], 17),
            ('scope', 'Tập ảnh', self.filter_scope, [ALL_SCOPE, COMMON_SCOPE], 33),
        ]:
            ttk.Label(filters, text=label).pack(side='left', padx=(0, 3))
            combo = ttk.Combobox(filters, textvariable=variable, values=values, state='readonly', width=width)
            combo.pack(side='left', padx=(0, 8))
            self.filters[key] = combo
        self.scope_label = ttk.Label(self, wraplength=900)
        self.scope_label.grid(row=5, column=0, sticky='ew', pady=(0, 4))
        table_frame = ttk.Frame(self)
        table_frame.grid(row=6, column=0, sticky='nsew')
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        self.table = ttk.Treeview(table_frame, columns=[k for k, _ in SUMMARY_COLUMNS], show='headings', height=3,
                                  selectmode='browse', style='Batch.Treeview')
        self.table.tag_configure('stripe', background='#f3f7f9')
        for key, label in SUMMARY_COLUMNS:
            self.table.heading(key, text=label)
            self.table.column(key, stretch=False, anchor='w' if key in ('method', 'attack', 'attack_parameter') else 'e')
        self.table.grid(row=0, column=0, sticky='nsew')
        self.empty_hint = ttk.Label(table_frame, text='Chọn thư mục ảnh PNG/BMP và bấm Chạy thử nghiệm để xem kết quả.')
        self.body_font = Font(self, font=ttk.Style(self).lookup('Treeview', 'font'))
        self.heading_font = Font(self, font=ttk.Style(self).lookup('Treeview.Heading', 'font'))
        vertical = ttk.Scrollbar(table_frame, command=self.table.yview)
        vertical.grid(row=0, column=1, sticky='ns')
        self.horizontal = ttk.Scrollbar(table_frame, orient='horizontal', command=self.table.xview)
        self.horizontal.grid(row=1, column=0, sticky='ew')
        self.horizontal.grid_remove()
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=self.horizontal.set)
        self.table.bind('<Configure>', self.resize_columns)
        self.legend = ttk.Label(self, wraplength=900)
        self.legend.grid(row=7, column=0, sticky='ew', pady=4)
        footer = ttk.Frame(self)
        footer.grid(row=8, column=0, sticky='ew')
        self.chart_button = ttk.Button(footer, text='Xem biểu đồ', command=self.show_chart,
                                        state='disabled', style='Batch.TButton')
        self.chart_button.pack(side='left')
        self.open_button = ttk.Button(footer, text='Mở thư mục kết quả', command=self.open_output, state='disabled', style='Batch.TButton')
        self.open_button.pack(side='left', padx=8)
        self.row_count = ttk.Label(footer)
        self.row_count.pack(side='right')
        for variable in (self.filter_scope, self.filter_method, self.filter_payload, self.filter_attack):
            variable.trace_add('write', self.show_summary)
        self.set_config_expanded(False)
        self.show_summary()
        self.bind('<Configure>', self.fit_layout)
        for variable in (self.source, self.payloads, self.seeds):
            variable.trace_add('write', self.changed)
        for _, enabled, values in self.attacks.values():
            enabled.trace_add('write', self.changed)
            values.trace_add('write', self.changed)

    def changed(self, *args):
        self.version += 1
        self.result = None
        self.open_button.configure(state='disabled')
        self.show_summary()
        self.plan.pack_forget()
        self.progress.configure(value=0)
        if self.active:
            self.progress_text.configure(text='Đang chạy cấu hình đã chụp; lựa chọn mới chưa có kết quả.')
        else:
            self.progress_text.grid_remove()

    def fit_layout(self, event):
        if event.widget != self:
            return
        self.legend.configure(wraplength=max(100, event.width - 4))
        self.scope_label.configure(wraplength=max(100, event.width - 4))
        self.progress_text.configure(wraplength=max(100, event.width - 4))
        self.fit_config()

    def fit_config(self, event=None):
        if not self.config_expanded:
            return
        content_height = self.config_content.winfo_reqheight()
        fixed = sum(widget.winfo_reqheight() for row in (0, 1, 3, 4, 5, 7, 8)
                    for widget in self.grid_slaves(row=row)) + 32
        height = min(content_height, max(70, self.winfo_height() - fixed - 80))
        self.config_container.configure(height=height)
        self.config_canvas.configure(scrollregion=(0, 0, self.config_canvas.winfo_width(), content_height))
        if height < content_height:
            self.config_scroll.grid()
        else:
            self.config_scroll.grid_remove()

    def toggle_config(self):
        self.set_config_expanded(not self.config_expanded)

    def set_config_expanded(self, expanded):
        self.config_expanded = expanded
        if expanded:
            self.config_container.grid()
            self.config_canvas.yview_moveto(0)
            self.fit_config()
        else:
            self.config_container.grid_remove()
        self.toggle_button.configure(text='Cấu hình nâng cao ▴' if expanded else 'Cấu hình nâng cao ▾')

    def resize_columns(self, event):
        minimums = [self.heading_font.measure(label) + 18 for _, label in SUMMARY_COLUMNS]
        minimums[2] = max(minimums[2], self.body_font.measure('Thay đổi kích thước') + 18)
        minimums[3] = max(minimums[3], self.body_font.measure('kernel_size=5') + 18)
        minimums[7] = max(minimums[7], self.body_font.measure('0.000000') + 18)
        available = max(1, event.width - 4)
        total_width = max(sum(minimums), available)
        extra = max(0, available - sum(minimums))
        weights = [1, 1, 3, 2, 1, 2, 1, 1, 1]
        widths = [w + extra * weight // sum(weights) for w, weight in zip(minimums, weights)]
        widths[-1] += total_width - sum(widths)
        for (key, _), width in zip(SUMMARY_COLUMNS, widths):
            self.table.column(key, width=width, minwidth=width)
        if total_width > available:
            self.horizontal.grid()
        else:
            self.horizontal.grid_remove()
        self.refresh_cells()

    def short_text(self, text, key):
        font = self.body_font
        available = int(self.table.column(key, 'width')) - 12
        if font.measure(text) <= available:
            return text
        while text and font.measure(text + '…') > available:
            text = text[:-1]
        return text + '…'

    def row_values(self, row):
        values = []
        for key, _ in SUMMARY_COLUMNS:
            value = row.get(key, MISSING)
            if key == 'attack':
                value = self.short_text(ATTACK_LABELS.get(value, str(value)), key)
            elif key == 'attack_parameter':
                value = self.short_text(parameter_text(value), key)
            elif key == 'eligible_images':
                value = count_fraction(value, row.get('expected_images'))
            elif key == 'success_cases':
                value = count_fraction(value, row.get('completed_cases'))
            else:
                value = display_number(value, percent=key == 'image_success_mean')
            values.append(value)
        return values

    def refresh_cells(self):
        for iid in self.table.get_children():
            if iid in self.row_data:
                self.table.item(iid, values=self.row_values(self.row_data[iid]))

    def show_chart(self):
        if not self.result or not self.row_data:
            return None
        from gui.batch_chart import prepare_charts, run_config, BatchChartWindow
        filters = {'Phương pháp': self.filter_method.get(), 'Payload': self.filter_payload.get(),
                   'Tác động': self.filter_attack.get(), 'Tập': self.filter_scope.get()}
        plots = prepare_charts(list(self.row_data.values()), self.result, filters, run_config(self.result))
        return BatchChartWindow(self, plots) if plots else None

    def choose_source(self):
        folder = filedialog.askdirectory(parent=self)
        if folder:
            self.source.set(folder)
            self.inspect()

    def capture_config(self):
        config = default_config()
        config['payload_levels'] = [{'kind': 'bytes', 'value': v} for v in integer_list(self.payloads.get())]
        config['seeds'] = integer_list(self.seeds.get())
        config['attacks'] = []
        for name, (key, enabled, values) in self.attacks.items():
            if enabled.get():
                tokens = [s.strip() for s in values.get().split(',') if s.strip()]
                if not tokens:
                    raise ValueError('Cần ít nhất một mức cho ' + ATTACK_LABELS[name])
                config['attacks'].extend({'name': name, 'parameters': {key: token}} for token in tokens)
        return batch_config(config)

    def inspect(self):
        try:
            entries = scan_directory(self.source.get())
            self.entries = entries
            config = self.capture_config()
            paths = [e['path'] for e in entries if e['status'] == 'ready']
            if not paths:
                raise ValueError('Không có ảnh PNG/BMP đọc được trong thư mục đã chọn.')
            counts = planned_counts(len(paths), config)
            self.plan.configure(text=f'{len(paths)} ảnh hợp lệ · {len(entries) - len(paths)} tệp bị loại · '
                f'{counts["embeddings"]} cấu hình nhúng · tối đa {counts["cases"]} ca.')
            self.plan.pack(fill='x', pady=(4, 0))
            return paths, config
        except (OSError, ValueError) as exc:
            self.compare.show_error(str(exc))
            return None

    def update_busy(self):
        self.run_button.configure(state='disabled' if self.app.busy else 'normal')
        self.cancel_button.configure(state='normal' if self.active and self.app.busy else 'disabled')

    def start(self):
        if self.app.busy:
            return
        captured = self.inspect()
        if captured is None:
            return
        paths, config = captured
        self.changed()
        # Keep the validated plan visible after clearing the previous result.
        counts = planned_counts(len(paths), config)
        self.plan.pack(fill='x', pady=(4, 0))
        token, compare_token = self.version, self.compare.version
        self.cancel_event = Event()
        event = self.cancel_event
        queue = Queue(maxsize=1)
        self.active = True
        self.empty_hint.place_forget()
        self.progress.configure(value=0, maximum=counts['cases'])
        self.progress_text.configure(text='Đang chạy; kết quả chưa đầy đủ.')
        self.progress_text.grid()
        service = self.app.service
        def report(value):
            try:
                queue.put_nowait(value)
            except Full:
                try:
                    queue.get_nowait()
                except Empty:
                    pass
                queue.put_nowait(value)
        def poll():
            if not self.active or not self.app.busy:
                return
            try:
                p = queue.get_nowait()
                if token == self.version and compare_token == self.compare.version:
                    self.progress.configure(value=p['completed'])
                    self.progress_text.configure(text=f'{p["completed"]}/{p["total"]} ca hoàn tất; '
                        f'{p["baselines"]}/{p["embeddings"]} baseline; ảnh: {p["image"]}. Kết quả chưa đầy đủ.')
            except Empty:
                pass
            if self.active and self.app.busy:
                self.after(80, poll)
        def completed(result):
            self.active = False
            self.update_busy()
            if token != self.version or compare_token != self.compare.version:
                self.progress_text.configure(text='Cấu hình cũ đã hoàn tất; lựa chọn hiện tại chưa có kết quả.')
                self.app.set_status('Bộ ảnh cấu hình cũ hoàn tất; bỏ hiển thị. Kết quả đã được lưu.')
                return
            self.present_result(result)
        def failed(exc):
            self.active = False
            self.update_busy()
            if token != self.version or compare_token != self.compare.version:
                self.progress_text.configure(text='Cấu hình cũ bị lỗi; lựa chọn hiện tại chưa có kết quả.')
                return
            self.progress_text.configure(text='Lỗi lần chạy; đầu ra có thể chưa đầy đủ: ' + str(exc))
        self.app.run_job(lambda: service.run_batch(paths, deepcopy(config), event, report), completed, failed)
        self.update_busy()
        self.after(80, poll)

    def cancel(self):
        if self.active:
            self.cancel_event.set()
            self.progress_text.configure(text='Đang hủy sau ca hiện tại; sẽ lưu các ca đã hoàn tất.')

    def present_result(self, result):
        self.result = result
        total = result.get('counts', {}).get('cases', 0)
        completed = result.get('completed_cases', 0)
        self.progress.configure(maximum=max(1, total), value=completed)
        status = result.get('status')
        if status == 'completed':
            self.progress.configure(value=max(1, total))
            caption = completed_caption(result)
        elif status == 'cancelled':
            caption = f'Đã hủy — kết quả chưa đầy đủ: {completed}/{total} ca đã chạy.'
        else:
            caption = f'Lỗi lần chạy ({status or MISSING}); đầu ra có thể chưa đầy đủ: {completed}/{total} ca.'
        self.progress_text.configure(text=caption + (' ' + result['history_warning'] if result.get('history_warning') else ''))
        self.progress_text.grid()
        self.open_button.configure(state='normal' if result.get('output_dir') else 'disabled')
        self.set_filter_options()
        self.show_summary()
        if result.get('summary'):
            self.set_config_expanded(False)
        self.app.set_status('Đã hoàn tất Bộ ảnh.' if status == 'completed' else
                            'Đã hủy — kết quả chưa đầy đủ.' if status == 'cancelled' else 'Lỗi Bộ ảnh; đầu ra có thể chưa đầy đủ.')

    def set_filter_options(self):
        rows = self.result.get('summary', []) if self.result else []
        payloads = [ALL, *[str(v) for v in sorted({r['payload_bytes'] for r in rows if 'payload_bytes' in r}, key=numeric_key)]]
        attacks = {r['attack'] for r in rows if 'attack' in r}
        attack_values = [ALL, *[ATTACK_LABELS.get(a, a) for a in sorted(attacks, key=lambda a:
            (list(ATTACK_LABELS).index(a) if a in ATTACK_LABELS else len(ATTACK_LABELS), a))]]
        for key, variable, values in [('payload', self.filter_payload, payloads),
                                      ('attack', self.filter_attack, attack_values)]:
            self.filters[key].configure(values=values)
            if variable.get() not in values:
                variable.set(ALL)

    def show_summary(self, *args):
        selected = self.table.selection()
        self.table.delete(*self.table.get_children())
        self.row_data = {}
        if not self.result:
            self.scope_label.grid_remove()
            self.legend.grid_remove()
            if not self.active:
                self.empty_hint.place(in_=self.table, relx=0.5, rely=0.5, anchor='center')
            self.chart_button.configure(state='disabled')
            self.row_count.configure(text='')
            return
        self.empty_hint.place_forget()
        common = self.filter_scope.get() == COMMON_SCOPE
        self.scope_label.configure(text=(
            'Tập chung chỉ gồm ảnh mà cả hai phương pháp khôi phục đúng trước tác động ở cùng tải nhúng.'
            if common else
            'Trước tác động tính mọi ảnh đã thử trích xuất, kể cả ca sai. Sau tác động chỉ tính ảnh đã khôi phục đúng trước đó.'))
        self.legend.configure(text=
            'Ảnh trong tập tính trên tổng ảnh nguồn. Lượt đúng / tổng tính trên các lượt đã thử. '
            'Tỷ lệ đúng lấy trung bình theo ảnh. BER TB tính từ các lượt xác định được BER.')
        self.scope_label.grid()
        self.legend.grid()
        rows = sorted(enumerate(self.result.get('summary', [])), key=lambda item: summary_sort_key(item[1]))
        for index, row in rows:
            if (row['scope'] == 'common') != common:
                continue
            if self.filter_method.get() != ALL and row.get('method') != self.filter_method.get():
                continue
            if self.filter_payload.get() != ALL and str(row.get('payload_bytes')) != self.filter_payload.get():
                continue
            if self.filter_attack.get() != ALL and ATTACK_LABELS.get(row.get('attack'), row.get('attack')) != self.filter_attack.get():
                continue
            iid = str(index)
            self.row_data[iid] = row
            self.table.insert('', 'end', iid=iid, values=self.row_values(row),
                              tags=('stripe',) if len(self.row_data) % 2 == 0 else ())
        if selected and selected[0] in self.row_data:
            self.table.selection_set(selected[0])
        count = len(self.row_data)
        self.chart_button.configure(state='normal' if count else 'disabled')
        self.row_count.configure(text=f'Đang xem {count} dòng.' if count else '0 dòng — không có dòng phù hợp.')

    def open_output(self):
        if self.result:
            os.startfile(self.result['output_dir'])
