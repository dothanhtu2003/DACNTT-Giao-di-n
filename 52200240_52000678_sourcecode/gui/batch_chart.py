"""Snapshot-only charts of measured image_success_mean; no experiment calls."""

from copy import deepcopy
import json
import math
from pathlib import Path
import re
import textwrap
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from PIL import Image, ImageTk

from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.patches import Patch

from gui.compare_chart import METHODS, COLORS
from gui.batch_panel import COMMON_SCOPE, ALL_SCOPE, summary_sort_key, parameter_text, count_fraction
from services.robustness import ATTACK_LABELS

SCOPE_NOTES = {
    'common': 'Ảnh mà cả hai phương pháp khôi phục đúng trước tác động ở cùng tải nhúng.',
    'all': 'Trước tác động tính cả lượt trích xuất sai. Sau tác động chỉ xét ảnh đã khôi phục đúng trước đó.',
}
LIMIT_NOTE = 'Tỷ lệ là trung bình theo ảnh. Phân số cạnh cột ghi số lượt khôi phục đúng trên tổng lượt đã thử.'


def number(value):
    return f'{value:g}'.replace('.', ',') if isinstance(value, (int, float)) else str(value)


def attack_label(name, raw):
    try:
        p = json.loads(raw)
    except (ValueError, TypeError):
        return ATTACK_LABELS.get(name, name) + '\n' + str(raw)
    known = {
        'none': ('Không tác động', None, ''),
        'jpeg': ('JPEG Q', 'quality', ''),
        'gaussian_noise': ('Gaussian σ=', 'sigma', ''),
        'salt_pepper': ('Muối tiêu ', 'amount', '%'),
        'contrast': ('Tương phản ×', 'alpha', ''),
        'brightness': ('Độ sáng Δ=', 'delta', ''),
        'blur': ('Mờ Gaussian k=', 'kernel_size', ''),
        'resize': ('Đổi kích thước ×', 'scale', ''),
        'crop': ('Cắt giữa ', 'fraction', '%'),
    }
    prefix, key, suffix = known.get(name, (ATTACK_LABELS.get(name, name) + ' ', None, ''))
    if name == 'none' and not p:
        return prefix
    if key in p:
        value = p[key]
        if name in ('salt_pepper', 'crop') and isinstance(value, (int, float)):
            value *= 100
        label = prefix + number(value) + suffix
        extra = {k: v for k, v in p.items() if k != key}
        if extra:
            label += '\n' + ', '.join(f'{k}={v}' for k, v in extra.items())
        return label
    return ATTACK_LABELS.get(name, name) + '\n' + parameter_text(raw)


def run_config(result):
    """Read optional saved config only; never infer seeds from case counts."""
    if isinstance(result.get('config'), dict):
        return deepcopy(result['config'])
    if result.get('output_dir'):
        try:
            data = json.loads((Path(result['output_dir']) / 'config.json').read_text(encoding='utf-8'))
            if data.get('run_id') == result.get('run_id') and isinstance(data.get('config'), dict):
                return data['config']
        except (OSError, ValueError):
            pass
    return {}


def prepare_charts(rows, result, filters, config=None):
    """Copy already-filtered rows, separate scopes/payloads; never aggregate metrics."""
    rows = deepcopy(rows)
    if len({r['scope'] for r in rows}) > 1:
        raise ValueError('Biểu đồ chỉ nhận một tập all hoặc common.')
    if not rows:
        return []
    config = config or {}
    methods = [m for m in METHODS if any(r.get('method') == m for r in rows)]
    scope = rows[0]['scope']
    groups_by_payload = {}
    for row in sorted(rows, key=summary_sort_key):
        if row.get('method') not in methods:
            continue
        try:
            params = json.dumps(json.loads(row['attack_parameter']), sort_keys=True, ensure_ascii=False)
        except (ValueError, TypeError):
            params = str(row['attack_parameter'])
        groups = groups_by_payload.setdefault(row['payload_bytes'], {})
        key = (row['attack'], params)
        group = groups.setdefault(key, {'attack': row['attack'], 'label': attack_label(row['attack'], params),
                                       'values': {}, 'images': {}, 'cases': {}})
        if row['method'] in group['values']:
            raise ValueError('Có dòng tổng hợp trùng cấu hình; không tự gộp dữ liệu.')
        rate = row.get('image_success_mean')
        group['values'][row['method']] = (float(rate) * 100 if isinstance(rate, (int, float))
            and not isinstance(rate, bool) and math.isfinite(rate) and 0 <= rate <= 1 else None)
        group['images'][row['method']] = count_fraction(row.get('eligible_images'), row.get('expected_images'))
        group['cases'][row['method']] = count_fraction(row.get('success_cases'), row.get('completed_cases'))
    plots = []
    warning = '' if result.get('status') == 'completed' and not result.get('incomplete') else 'KẾT QUẢ CHƯA ĐẦY ĐỦ — ' + (
        'Đã hủy' if result.get('status') == 'cancelled' else str(result.get('status') or 'chưa xác định trạng thái'))
    seeds = config.get('seeds')
    seed_note = ('Seed nhiễu từ cấu hình: ' + ', '.join(map(str, seeds)) + '; tác động xác định không dùng seed.'
                 if isinstance(seeds, list) and seeds else '')
    for payload, groups in groups_by_payload.items():
        items = list(groups.values())
        plots.append({'run_id': result.get('run_id') or 'Thiếu run ID', 'scope': scope,
            'scope_note': SCOPE_NOTES.get(scope, 'Thiếu thông tin tập ảnh'), 'payload': payload,
            'methods': methods[:], 'groups': items, 'warning': warning, 'seed_note': seed_note,
            'filters': deepcopy(filters), 'attacks': list(dict.fromkeys(ATTACK_LABELS.get(g['attack'], g['attack']) for g in items)),
            'limit_note': LIMIT_NOTE})
    return plots


def wrapped(text, width):
    return '\n'.join(textwrap.fill(line, width=width, break_long_words=True, break_on_hyphens=False)
                     for line in text.split('\n'))


def chart_display_groups(plot):
    """Partition presentation only; missing methods/NA never count as zero."""
    visible, zero = [], []
    for group in plot['groups']:
        target = zero if all(group['values'].get(m) == 0 for m in plot['methods']) else visible
        target.append(deepcopy(group))
    return visible, zero


def chart_figure(plot, show_footer=True):
    """Same figure for GUI and PNG; complete labels, no relative normalization."""
    groups, zero_groups = chart_display_groups(plot)
    methods = plot['methods']
    all_groups = plot['groups']
    label_width = 12 if len(groups) > 6 else 24
    labels = []
    varying_counts = any(len({g['images'].get(m) for g in all_groups}) > 1 for m in methods)
    for group in groups:
        counts = '; '.join(f'{m}: {group["images"].get(m) if group["images"].get(m) is not None else "NA"} ảnh' for m in methods)
        labels.append(wrapped(group['label'], label_width) + ('\n' + wrapped(counts, label_width) if varying_counts else ''))
    title = f'Tải nhúng {plot["payload"]} byte · Khôi phục đúng toàn bộ gói'
    notes = [f'Run ID: {plot["run_id"]}', 'Tập: ' + plot['scope_note'],
             'Tác động trong biểu đồ: ' + ', '.join(plot['attacks']),
             'Bộ lọc lúc mở: ' + '; '.join(f'{k}: {v}' for k, v in plot['filters'].items())]
    for method in methods:
        counts = {g['images'].get(method) for g in all_groups}
        notes.append(f'{method}, payload {plot["payload"]} byte: ' +
                     (f'{next(iter(counts))} ảnh nguồn trong tập.' if len(counts) == 1 and None not in counts else 'Số ảnh trong tập ghi ở từng nhóm.'))
    if plot['seed_note']:
        notes.append(plot['seed_note'])
    if plot['warning']:
        notes.append(plot['warning'])
    counts_note = (' · '.join(f'{m} {all_groups[0]["images"].get(m) or "NA"} ảnh' for m in methods)
                   if not varying_counts else 'Số ảnh trong tập ghi ở từng nhóm.')
    scope_label = COMMON_SCOPE if plot['scope'] == 'common' else ALL_SCOPE
    header = wrapped(f'{scope_label} · {counts_note}\nNhãn cột ghi tỷ lệ đúng và số lượt đúng / tổng lượt đã thử.', 105)
    if plot['warning']:
        header += '\n' + plot['warning']
    zero_note = ''
    if zero_groups:
        entries = []
        for group in zero_groups:
            counts = ', '.join(f'{m} {group["cases"].get(m, "NA")}' for m in methods)
            entries.append(group['label'].replace('\n', ' ') + f' ({counts})')
        zero_note = 'Cấu hình có tỷ lệ 0% · ' + ' · '.join(entries) + '\n'
    footer = wrapped(zero_note + ('\n'.join(notes) + '\n' + plot['limit_note'] if show_footer else ''), 120).strip()
    top_inches = .75 + .17 * (header.count('\n') + 1)
    footer_inches = .17 * (footer.count('\n') + 1) + .3 if footer else .45
    bottom_inches = footer_inches + .6 + .19 * max((label.count('\n') + 1 for label in labels), default=1)
    height = top_inches + 3.5 + bottom_inches
    fig = Figure(figsize=(max(10, len(groups) * 1.15), height), dpi=100, facecolor='white')
    FigureCanvasAgg(fig)
    fig.text(.04, 1 - .16 / height, title, ha='left', va='top', fontsize=13, weight='bold')
    fig.text(.04, 1 - .5 / height, header, ha='left', va='top', fontsize=9,
             color='#b42318' if plot['warning'] else '#1d2939')
    ax = fig.add_axes([.09, bottom_inches / height, .87, 3.5 / height])
    ax.set_ylim(0, 100)
    ax.set_yticks([0, 20, 40, 60, 80, 100], labels=['0%', '20%', '40%', '60%', '80%', '100%'])
    ax.set_ylabel('Tỷ lệ khôi phục đúng TB theo ảnh (%)')
    ax.set_axisbelow(True)
    ax.grid(axis='y', color='#e4e7ec')
    width = .32 if len(methods) == 2 else .48
    for method in methods:
        color = COLORS[METHODS.index(method)]
        for index, group in enumerate(groups):
            x = index + (methods.index(method) - (len(methods) - 1) / 2) * width
            value = group['values'].get(method)
            if value is not None:
                ax.bar(x, value, width=width * .9, color=color)
                label = f'{value:.2f}'.rstrip('0').rstrip('.') + '%'
                cases = group['cases'].get(method)
                if cases:
                    label += f'\n{cases}'
                inside = value >= 90
                ax.annotate(label, (x, value), xytext=(0, -5 if inside else 4), textcoords='offset points',
                            ha='center', va='top' if inside else 'bottom', fontsize=8,
                            color='white' if inside else '#1d2939')
            else:
                ax.annotate('Không xác định', (x, 0), xytext=(0, 8), textcoords='offset points',
                            ha='center', va='bottom', rotation=90, fontsize=8, color='#596579')
    ax.set_xlim(-.65, max(1, len(groups)) - .35)
    if not groups:
        ax.text(.5, .5, 'Tất cả cấu hình đang chọn đều 0%\nDanh sách đầy đủ ở dưới biểu đồ.',
                transform=ax.transAxes, ha='center', va='center', color='#596579')
    ax.set_xticks(range(len(groups)), labels=labels, fontsize=9)
    ax.legend(handles=[Patch(facecolor=COLORS[METHODS.index(m)], label=m) for m in methods],
              loc='upper left', bbox_to_anchor=(0, -(bottom_inches - footer_inches - .4) / 3.5), ncols=len(methods), frameon=False)
    if footer:
        fig.text(.04, .18 / height, footer, ha='left', va='bottom', fontsize=9, color='#596579')
    return fig


def save_png(figure, path):
    figure.savefig(path, format='png', dpi=160, bbox_inches='tight', pad_inches=.25)


class BatchChartWindow(tk.Toplevel):
    def __init__(self, parent, plots):
        super().__init__(parent)
        self.title('Biểu đồ Bộ ảnh — bản chụp kết quả đang lọc')
        self.geometry('1000x760')
        self.minsize(650, 450)
        self.plots = deepcopy(plots)
        self.figures = []
        self.photos = []
        self._labels = []
        self._previews = []
        self._min_widths = []
        self._resize_timer = None
        self._current_width = None

        toolbar = ttk.Frame(self, padding=(12, 6))
        toolbar.pack(fill='x')
        self.show_notes = tk.BooleanVar(value=False)
        ttk.Checkbutton(toolbar, text='Hiện miêu tả / ghi chú chi tiết dưới biểu đồ',
                        variable=self.show_notes, command=self.toggle_notes).pack(side='left')

        container = ttk.Frame(self)
        container.pack(fill='both', expand=True)
        container.rowconfigure(0, weight=1)
        container.columnconfigure(0, weight=1)
        self.scroll_canvas = tk.Canvas(container, background='white', highlightthickness=0)
        self.scroll_canvas.grid(row=0, column=0, sticky='nsew')
        vertical = ttk.Scrollbar(container, command=self.scroll_canvas.yview)
        horizontal = ttk.Scrollbar(container, orient='horizontal', command=self.scroll_canvas.xview)
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        self.scroll_canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        content = ttk.Frame(self.scroll_canvas)
        self.canvas_window = self.scroll_canvas.create_window((0, 0), window=content, anchor='nw')
        content.bind('<Configure>', lambda e: self.scroll_canvas.configure(scrollregion=self.scroll_canvas.bbox('all')))

        def _on_mousewheel(event):
            self.scroll_canvas.yview_scroll(int(-1 * (event.delta / 120)), 'units')

        self.bind('<MouseWheel>', _on_mousewheel)
        self.scroll_canvas.bind('<MouseWheel>', _on_mousewheel)
        content.bind('<MouseWheel>', _on_mousewheel)
        self.bind('<Escape>', lambda event: self.close())

        for index, plot in enumerate(self.plots):
            panel = ttk.Frame(content)
            panel.pack(fill='x', pady=10)
            panel.bind('<MouseWheel>', _on_mousewheel)
            ttk.Button(panel, text=f'Lưu PNG · Payload {plot["payload"]} byte',
                       command=lambda i=index: self.choose_save(i)).pack(anchor='w', padx=10)
            fig = chart_figure(plot, show_footer=self.show_notes.get())
            self.figures.append(fig)
            visible, _ = chart_display_groups(plot)
            min_width = max(10, len(visible) * 1.15)
            self._min_widths.append(min_width)
            # Agg pixels keep the preview's size predictable on scaled Windows displays.
            fig.canvas.draw()
            preview = Image.frombytes('RGBA', fig.canvas.get_width_height(), bytes(fig.canvas.buffer_rgba()))
            self._previews.append(preview)
            photo = ImageTk.PhotoImage(preview, master=self)
            self.photos.append(photo)
            label = ttk.Label(panel, image=photo)
            label.pack(padx=10)
            label.bind('<MouseWheel>', _on_mousewheel)
            self._labels.append(label)

        self.scroll_canvas.bind('<Configure>', self._on_canvas_configure)
        self.protocol('WM_DELETE_WINDOW', self.close)

    def toggle_notes(self):
        show = self.show_notes.get()
        width = self._current_width or self.scroll_canvas.winfo_width() or 1000
        for index, plot in enumerate(self.plots):
            min_width = self._min_widths[index]
            target_width_in = max(min_width, (width - 24) / 100.0)
            self.figures[index].clear()
            fig = chart_figure(plot, show_footer=show)
            fig.set_figwidth(target_width_in)
            self.figures[index] = fig
            fig.canvas.draw()
            preview = Image.frombytes('RGBA', fig.canvas.get_width_height(), bytes(fig.canvas.buffer_rgba()))
            self._previews[index] = preview
            photo = ImageTk.PhotoImage(preview, master=self)
            self.photos[index] = photo
            self._labels[index].configure(image=photo)
        self.scroll_canvas.configure(scrollregion=self.scroll_canvas.bbox('all'))

    def _on_canvas_configure(self, event):
        canvas_width = event.width
        max_min_width_px = int(max(self._min_widths, default=10) * 100)
        content_width = max(canvas_width, max_min_width_px)
        self.scroll_canvas.itemconfig(self.canvas_window, width=content_width)
        self.scroll_canvas.configure(scrollregion=self.scroll_canvas.bbox('all'))

        if self._current_width is not None and abs(canvas_width - self._current_width) < 15:
            return

        target_width_px = max(content_width - 24, max_min_width_px - 24)
        for i, preview in enumerate(self._previews):
            if preview.width != target_width_px:
                scaled = preview.resize((target_width_px, preview.height), Image.Resampling.BILINEAR)
                temp_photo = ImageTk.PhotoImage(scaled, master=self)
                self.photos[i] = temp_photo
                self._labels[i].configure(image=temp_photo)

        if self._resize_timer is not None:
            try:
                self.after_cancel(self._resize_timer)
            except Exception:
                pass
        self._resize_timer = self.after(100, lambda w=canvas_width: self._redraw_figures(w))

    def _redraw_figures(self, width):
        self._resize_timer = None
        if not self.winfo_exists():
            return
        self._current_width = width
        for index, plot in enumerate(self.plots):
            min_width = self._min_widths[index]
            target_width_in = max(min_width, (width - 24) / 100.0)
            fig = self.figures[index]
            fig.set_figwidth(target_width_in)
            fig.canvas.draw()
            preview = Image.frombytes('RGBA', fig.canvas.get_width_height(), bytes(fig.canvas.buffer_rgba()))
            self._previews[index] = preview
            photo = ImageTk.PhotoImage(preview, master=self)
            self.photos[index] = photo
            self._labels[index].configure(image=photo)
        self.scroll_canvas.configure(scrollregion=self.scroll_canvas.bbox('all'))

    def choose_save(self, index):
        plot = self.plots[index]
        run_id = re.sub(r'[^\w-]', '_', plot['run_id'])
        attacks = re.sub(r'[^\w-]', '_', '_'.join(dict.fromkeys(g['attack'] for g in plot['groups'])))
        path = filedialog.asksaveasfilename(parent=self, title='Lưu biểu đồ PNG', defaultextension='.png',
            filetypes=[('Ảnh PNG', '*.png')], initialfile=f'{run_id}_{plot["scope"]}_payload_{plot["payload"]}_{attacks}_{index + 1}.png')
        if path:
            try:
                save_png(self.figures[index], path)
            except OSError as exc:
                messagebox.showerror('Không lưu được biểu đồ', str(exc), parent=self)

    def close(self):
        if self._resize_timer is not None:
            try:
                self.after_cancel(self._resize_timer)
            except Exception:
                pass
            self._resize_timer = None
        for figure in self.figures:
            figure.clear()
        self.destroy()
        self.photos.clear()
        self._previews.clear()
        self._labels.clear()
