import os
import sys
import time
import threading
import queue
import struct
import subprocess
import re
from dataclasses import dataclass
from typing import Optional

# Optional Pillow for JPEG image support in Tk
try:
    from PIL import Image, ImageTk  # type: ignore
    _PIL_OK = True
except Exception:
    _PIL_OK = False

# Try importing tkinter from stdlib; if missing, user may need to install the Tcl/Tk optional feature for Python
try:
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog
except Exception as e:
    print("Tkinter is not available. Please ensure Python was installed with Tcl/Tk support.")
    raise

# Optional matplotlib for plotting
try:
    import matplotlib  # type: ignore
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
    from matplotlib.figure import Figure
    from matplotlib.ticker import MaxNLocator, MultipleLocator, FuncFormatter, FixedLocator, FixedFormatter, NullLocator  # type: ignore
    _MPL_OK = True
except Exception:
    _MPL_OK = False

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..'))

# Resolve simulator directories (support both can_simulator/simulator_can naming)
def _first_existing(*paths: str) -> str:
    for p in paths:
        ap = os.path.abspath(os.path.join(ROOT, p))
        if os.path.isdir(ap):
            return ap
    # Fallback to first as absolute (even if missing) to keep error messaging consistent
    return os.path.abspath(os.path.join(ROOT, paths[0]))

CAN_DIR = _first_existing('can_simulator', 'simulator_can')
LIN_DIR = _first_existing('lin_simulator', 'simulator_lin')
 
# LIN ID 필터 및 길이 규격: 기본값은 LDF 로드 시 갱신됨
LIN_ALLOWED_IDS = {0x29}
LIN_EXPECTED_DLC = {0x29: 8}

# Brand / UI colors (match Web GUI)
BRAND_COLOR = '#143e66'
BTN_BG = '#143e66'
BTN_FG = '#e6f0ff'

# Globals for background processes
rx_proc_can_peak: Optional[subprocess.Popen] = None
rx_proc_lin_peak: Optional[subprocess.Popen] = None
# stdout reader threads
_can_reader_thread: Optional[threading.Thread] = None
_lin_reader_thread: Optional[threading.Thread] = None

# Track (proto, id) pairs currently being transmitted by the GUI
active_tx_ids: set[tuple[str, int]] = set()
active_tx_lock = threading.Lock()

tx_proc_can: Optional[subprocess.Popen] = None
tx_proc_lin: Optional[subprocess.Popen] = None

# Backend connection states
can_connected_backend: Optional[str] = None
can_connected_baud: Optional[int] = None
lin_connected_backend: Optional[str] = None
lin_connected_baud: Optional[int] = None


@dataclass
class BusFrame:
    proto: str
    can_id: int
    payload: bytes
    src_addr: str
    direction: str = 'RX'


    


def decode(frame: BusFrame) -> str:
    p = frame.payload
    out = ''
    if len(p) >= 6 and p[0] == 0xA1:
        var_id = p[1]
        try:
            val = struct.unpack('>f', p[2:6])[0]
            out += f"XCP SET var=0x{var_id:02X} value={val}"
        except struct.error:
            pass
    return out


class DesktopGUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title('UNICK SIMULATOR DESKTOP')
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        # Allow user to freely resize the window (revert to original behavior)
        try:
            self.root.resizable(True, True)
        except Exception:
            pass
        # Suppress info popups during normal shutdown
        self.shutting_down: bool = False
        # Map of (proto, id) -> tree item id for live-updating table
        self.row_index: dict[tuple[str, int], str] = {}
        # Time-zero baselines per protocol for relative timestamps after Start TX
        self.time_zero_can: Optional[float] = None
        self.time_zero_lin: Optional[float] = None
        # Simple RX counters and status text
        self.rx_counts = {'CAN': 0, 'LIN': 0}
        self.rx_status_var = tk.StringVar(value='RX CAN: 0 | LIN: 0')
        # PEAK bridge process liveness flags
        self.peak_can_running: bool = False
        self.peak_lin_running: bool = False
        # Periodic TX preview timers (UI-side) to show time progressing even without RX echo
        self._tx_can_after: Optional[str] = None
        self._tx_lin_after: Optional[str] = None
        self._tx_can_id: Optional[int] = None
        self._tx_lin_id: Optional[int] = None
        self._tx_can_period_ms: float = 0.0
        self._tx_lin_period_ms: float = 0.0
        self._tx_can_data_hex: str = ''
        self._tx_lin_data_hex: str = ''
        # LIN RX refresh (display smoothing to reflect desired period)
        self._rx_lin_after: Optional[str] = None
        self._rx_lin_period_ms: float = 0.0
        self._last_rx_payload_by_id: dict[int, bytes] = {}
        # LDF state (optional)
        self.ldf_path: Optional[str] = None
        self.ldf_text: str = ''
        self.ldf_frames_by_id: dict[int, str] = {}
        # LDF roles/publisher info and TX-eligible IDs
        self._ldf_master_node: Optional[str] = None
        self._ldf_publishers_by_id: dict[int, str] = {}
        self._ldf_tx_ids: list[int] = []
        # Placeholder for possible advanced decoder callable: (id:int, payload:bytes)->str
        self._ldf_advanced_decoder = None
        # Optional advanced frame model map (id->frame model from parser)
        self._ldf_id_to_frame = None
        # DBC state (optional, for CAN)
        self.dbc_path: Optional[str] = None
        self.dbc_text: str = ''
        self.dbc_frames_by_id: dict[int, str] = {}
        self._dbc_basic_signals_by_id: dict[int, list[dict]] = {}
        self._dbc_signal_choices: dict[tuple[int, str], dict[int, str]] = {}
        self._dbc_id_to_message = None
        self._dbc_advanced_decoder = None
        # Track child rows (signals) under each parent iid
        self._signal_rows_by_parent: dict[str, dict[str, str]] = {}
        # Track expansion state for rows (iids)
        self._expanded_rows: set[str] = set()
        # Map from iid back to (proto, id)
        self.row_key_by_iid: dict[str, tuple[str, int]] = {}
        # LDF representation maps
        self._ldf_representation_types: dict[str, dict] = {}
        self._ldf_signal_to_type: dict[str, str] = {}
        # Suppress error popup when intentionally stopping LIN PEAK
        self._suppress_peak_lin_error: bool = False
        # Plotting state
        self._signal_history: dict[tuple[str, int, str], list[tuple[float, float]]] = {}
        self._signal_by_child_iid: dict[str, tuple[str, str, int]] = {}
        self._plot_windows: dict[tuple[str, int, str], dict] = {}
        # Cache of quick logical/choice lookup for labels
        # no dedicated structure needed; use existing LDF/DBC maps via helper
        # Shared queue for inter-thread communication
        self.shared_queue: "queue.Queue[BusFrame]" = queue.Queue()
        # Cache last RX payload per (proto,id) for expand-on-click
        self._last_rx_payload_by_key: dict[tuple[str, int], bytes] = {}
        # LIN TX control widgets (for enable/disable and value updates)
        self.lin_id_cb = None  # type: ignore
        self.lin_data_entry = None  # type: ignore
        self.lin_period_entry = None  # type: ignore
        self.lin_checksum_cb = None  # type: ignore
        self.lin_start_btn = None  # type: ignore
        # Tree sorting state
        self._tree_sort_reverse: dict[str, bool] = {}
        self._tree_sort_active: Optional[str] = None

        # Build views
        self.home_frame = ttk.Frame(self.root)
        self.main_frame = ttk.Frame(self.root)
        self.current_section = 'CAN'
        self._build_home()
        self._build_main_view()

        # Start with HOME view
        self._show_home()

        # Start UI pump loop
        # Initialize Matplotlib theme (if available)
        try:
            self._init_matplotlib_style()
        except Exception:
            pass
        self._pump_timer()

    # --- Matplotlib styling (compact, clean) ---
    def _init_matplotlib_style(self) -> None:
        """Apply a compact, clean Matplotlib theme for embedded plots.

        Keeps fonts slightly smaller and grid subtle so long labels fit better.
        """
        if not _MPL_OK:
            return
        try:
            # Global rcParams – modest reductions only
            matplotlib.rcParams.update({
                'figure.facecolor': '#ffffff',
                'axes.facecolor': '#ffffff',
                'axes.edgecolor': '#c8cfd8',
                'axes.labelcolor': '#333333',
                'axes.titlesize': 10,
                'axes.labelsize': 9,
                'xtick.labelsize': 8,
                'ytick.labelsize': 8,
                'xtick.color': '#444444',
                'ytick.color': '#444444',
                'legend.fontsize': 8,
                'figure.titlesize': 11,
                'savefig.facecolor': '#ffffff',
            })
        except Exception:
            pass

    def _style_axes_pretty(self, ax) -> None:
        """Consistent axis styling: subtle grid, light spines, compact ticks."""
        try:
            # Ticks and labels a bit smaller
            ax.tick_params(axis='both', labelsize=8, colors='#444444', length=3, pad=2)
            # Subtle grid (major + minor)
            ax.grid(True, which='major', color='#e3e6ea', linewidth=0.8, alpha=0.8)
            try:
                # Enable minor ticks only for X; disable for Y to avoid fractional Y gridlines
                ax.minorticks_on()
                try:
                    ax.yaxis.set_minor_locator(NullLocator())
                except Exception:
                    pass
                # Minor grid on X only
                try:
                    ax.grid(True, which='minor', axis='x', color='#eef2f6', linewidth=0.6, alpha=0.6, linestyle=':')
                except Exception:
                    ax.grid(True, which='minor', color='#eef2f6', linewidth=0.6, alpha=0.6, linestyle=':')
            except Exception:
                pass
            # Clean spines: hide top/right, soften left/bottom
            for side in ('top', 'right'):
                try:
                    ax.spines[side].set_visible(False)
                except Exception:
                    pass
            for side in ('left', 'bottom'):
                try:
                    ax.spines[side].set_color('#c8cfd8')
                    ax.spines[side].set_linewidth(0.9)
                except Exception:
                    pass
        except Exception:
            pass

    def _ldf_get_representation_info(self, signal_name: str) -> dict:
        """Return representation info dict for a given LIN signal name.

        Prefers Signal_representation mapping; falls back to a same-name
        type in Signal_encoding_types if mapping is missing.
        { 'logical': {int->label}, 'physical': {min,max,scale,offset,name} }
        """
        try:
            rep_types = getattr(self, '_ldf_representation_types', {}) or {}
            sig_to_type = getattr(self, '_ldf_signal_to_type', {}) or {}
            tname = sig_to_type.get(signal_name)
            if not tname and signal_name in rep_types:
                tname = signal_name
            return rep_types.get(tname) or {}
        except Exception:
            return {}

    def _apply_ldf_y_axis(self, ax, proto: str, can_id: int, sig_name: str) -> None:
        """Configure Y axis ticks/labels/limits from database definitions.

        Behavior:
        - LIN logical: ticks from logical_value; labels as "n(label)"; exclude entries containing 'Invalid'
          Y-limits span min..max with a small margin.
        - LIN physical: limits from physical_value min/max; step from scale; integer-aware formatter.
        - CAN: if choices exist, use integer ticks with labels; otherwise leave default integer locator.
        """
        try:
            if proto == 'LIN':
                info = self._ldf_get_representation_info(sig_name)
                logical = info.get('logical') if isinstance(info, dict) else None
                phys = info.get('physical') if isinstance(info, dict) else None
                if isinstance(logical, dict) and logical:
                    # Normalize to int keys and filter 'Invalid'
                    pairs = []
                    for k, v in logical.items():
                        try:
                            ik = int(k)
                        except Exception:
                            continue
                        if re.search(r"\binvalid\b", str(v), re.IGNORECASE):
                            continue
                        pairs.append((ik, str(v)))
                    if not pairs:
                        pairs = [(int(k), str(v)) for k, v in logical.items()]
                    pairs.sort(key=lambda kv: kv[0])
                    ticks = [k for (k, _v) in pairs]
                    labels = [f"{k}({v})" for (k, v) in pairs]
                    # Apply fixed ticks and labels robustly
                    ax.yaxis.set_major_locator(FixedLocator(ticks))
                    ax.yaxis.set_major_formatter(FixedFormatter(labels))
                    # Disable Y minor ticks so only integer/discrete ticks appear
                    try:
                        ax.yaxis.set_minor_locator(NullLocator())
                    except Exception:
                        pass
                    # Set limits with margin; handle single-value gracefully
                    ymin = float(min(ticks))
                    ymax = float(max(ticks))
                    rng = max(0.0, ymax - ymin)
                    margin = 0.2 * (rng if rng > 0 else 1.0)
                    if rng == 0.0:
                        ymin -= 0.5
                        ymax += 0.5
                    ax.set_ylim(ymin - margin, ymax + margin)
                    return
                if isinstance(phys, dict):
                    ymin = float(phys.get('min', 0.0))
                    ymax = float(phys.get('max', 1.0))
                    if not (ymax > ymin):
                        ymax = ymin + 1.0
                    ax.set_ylim(ymin, ymax)
                    # Step from scale (fallback to 1.0)
                    try:
                        step = float(phys.get('scale', 1.0))
                    except Exception:
                        step = 1.0
                    if not (step > 0):
                        step = 1.0
                    rng = max(0.0, ymax - ymin)
                    # If range/step would yield too many ticks, switch to MaxNLocator to avoid errors
                    try:
                        est_ticks = (rng / step) if step > 0 else 10.0
                    except Exception:
                        est_ticks = 10.0
                    if est_ticks <= 50 and rng <= 1e7:
                        ax.yaxis.set_major_locator(MultipleLocator(step))
                    else:
                        # Use an integer-aware locator with limited bins
                        try:
                            ax.yaxis.set_major_locator(MaxNLocator(nbins=6, integer=True, min_n_ticks=3))
                        except Exception:
                            ax.yaxis.set_major_locator(MaxNLocator(nbins=6, integer=True))
                    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, pos: (str(int(round(v))) if abs(v-round(v))<1e-9 else (f"{v:.3f}".rstrip('0').rstrip('.')))))
                    try:
                        ax.yaxis.set_minor_locator(NullLocator())
                    except Exception:
                        pass
                    return
            # CAN or fallback: if we have choice mapping, use it
            mapping = self._get_signal_mapping(proto, can_id, sig_name)
            if mapping:
                # Filter out labels like 'Invalid' to mirror LIN behavior
                pairs = []
                for k in mapping.keys():
                    v = mapping.get(k)
                    if v is None:
                        continue
                    if re.search(r"\binvalid\b", str(v), re.IGNORECASE):
                        continue
                    pairs.append((int(k), str(v)))
                if not pairs:
                    pairs = [(int(k), str(v)) for k, v in mapping.items()]
                pairs.sort(key=lambda kv: kv[0])
                ticks = [k for (k, _v) in pairs]
                labels = [f"{k}({mapping.get(k, _v)})" for (k, _v) in pairs]
                ax.yaxis.set_major_locator(FixedLocator(ticks))
                ax.yaxis.set_major_formatter(FixedFormatter(labels))
                try:
                    ax.yaxis.set_minor_locator(NullLocator())
                except Exception:
                    pass
                ymin = float(min(ticks)); ymax = float(max(ticks))
                rng = max(0.0, ymax - ymin)
                margin = 0.2 * (rng if rng > 0 else 1.0)
                if rng == 0.0:
                    ymin -= 0.5; ymax += 0.5
                ax.set_ylim(ymin - margin, ymax + margin)
        except Exception:
            pass

    def _lookup_signal_label(self, proto: str, can_id: int, sig_name: str, int_value: int) -> Optional[str]:
        """Return a human-readable label for a signal integer value if defined.

        - LIN: use LDF logical_value mapping
        - CAN: use DBC choices
        """
        try:
            if proto == 'LIN':
                info = self._ldf_get_representation_info(sig_name)
                logical = info.get('logical') if isinstance(info, dict) else None
                if isinstance(logical, dict) and (int_value in logical):
                    return str(logical[int_value])
            elif proto == 'CAN':
                ch = (self._dbc_signal_choices or {}).get((can_id, sig_name), {})
                if int_value in ch:
                    return str(ch[int_value])
        except Exception:
            pass
        return None

    def _get_signal_mapping(self, proto: str, can_id: int, sig_name: str) -> dict[int, str]:
        """Return full mapping of integer -> label for a signal, if defined; else empty dict."""
        try:
            if proto == 'LIN':
                info = self._ldf_get_representation_info(sig_name)
                logical = info.get('logical') if isinstance(info, dict) else None
                if isinstance(logical, dict):
                    # ensure int keys
                    out: dict[int, str] = {}
                    for k, v in logical.items():
                        try:
                            out[int(k)] = str(v)
                        except Exception:
                            continue
                    return out
            elif proto == 'CAN':
                ch = (self._dbc_signal_choices or {}).get((can_id, sig_name), {})
                out2: dict[int, str] = {}
                for k, v in ch.items():
                    try:
                        out2[int(k)] = str(v)
                    except Exception:
                        continue
                return out2
        except Exception:
            pass
        return {}

    # -------- HOME (landing) --------
    def _build_home(self) -> None:
        f = self.home_frame
        for w in f.winfo_children():
            w.destroy()
        # Top brand bar
        top = ttk.Frame(f, padding=(10, 10, 10, 0))
        top.pack(side=tk.TOP, fill=tk.X)
        brand = tk.Frame(top, bg='white', highlightthickness=1, highlightbackground='#e0e0e0')
        brand.pack(pady=(0, 24))
        bt = tk.Label(brand, text='UNICK', fg=BRAND_COLOR, bg='white')
        bt2 = tk.Label(brand, text='SIMULATOR', fg=BRAND_COLOR, bg='white')
        # Scale fonts responsively-ish
        try:
            import tkinter.font as tkfont
            size = 36
            bt.configure(font=tkfont.Font(family='Segoe UI', size=size, weight='bold'))
            bt2.configure(font=tkfont.Font(family='Segoe UI', size=size, weight='bold'))
        except Exception:
            pass
        bt.pack(side=tk.LEFT, padx=16, pady=10)
        bt2.pack(side=tk.LEFT, padx=8, pady=10)
        # Simple menu (no image)
        menu = ttk.Frame(f, padding=(10, 0, 10, 10))
        menu.pack(fill=tk.BOTH, expand=True)
        def make_btn(parent, text, cmd):
            b = tk.Button(parent, text=text, command=cmd, bg=BTN_BG, fg=BTN_FG, relief=tk.RAISED)
            b.configure(width=18, height=3)
            return b
        make_btn(menu, 'CAN', lambda: self._show_main('CAN')).pack(pady=8)
        make_btn(menu, 'LIN', lambda: self._show_main('LIN')).pack(pady=8)
        make_btn(menu, 'XCP', lambda: self._show_main('XCP')).pack(pady=8)
        make_btn(menu, 'UDS', lambda: self._show_main('UDS')).pack(pady=8)

    def _show_home(self) -> None:
        self.main_frame.pack_forget()
        self.home_frame.pack(fill=tk.BOTH, expand=True)

    def _show_main(self, section: str) -> None:
        # section in {'LIN','CAN','XCP','UDS'}
        self.home_frame.pack_forget()
        self.main_frame.pack(fill=tk.BOTH, expand=True)
        # Update section label and UI visibility
        self.current_section = section
        self.section_var.set(f"{section} SIMULATOR")
        self._update_section_ui()
        # Fit window so the trace area is fully visible when entering CAN/LIN
        if section in ('CAN', 'LIN'):
            self._fit_window_to_main()

    # -------- MAIN (controls + monitor) --------
    def _build_main_view(self) -> None:
        f = self.main_frame
        for w in f.winfo_children():
            w.destroy()
        # Header with Home button and section label
        header = ttk.Frame(f, padding=8)
        header.pack(side=tk.TOP, fill=tk.X)
        tk.Button(header, text='⟵ Home', command=self._show_home).pack(side=tk.LEFT)
        self.section_var = tk.StringVar(value='CAN SIMULATOR')
        sec = tk.Label(header, textvariable=self.section_var, fg=BRAND_COLOR)
        try:
            import tkinter.font as tkfont
            sec.configure(font=tkfont.Font(family='Segoe UI', size=16, weight='bold'))
        except Exception:
            pass
        sec.pack(side=tk.LEFT, padx=12)
        # Right side: Graph button + RX status
        status = tk.Label(header, textvariable=self.rx_status_var, fg='#666')
        status.pack(side=tk.RIGHT)
        ttk.Button(header, text='Graph', command=self._on_plot_button).pack(side=tk.RIGHT, padx=(0,8))

        # Controls row
        ctrl = ttk.Frame(f, padding=8)
        ctrl.pack(side=tk.TOP, fill=tk.X)

        # CAN controls
        self.can_frame = ttk.LabelFrame(ctrl, text='CAN Controls', padding=6)
        self.can_frame.pack(side=tk.LEFT, padx=6)
        ttk.Label(self.can_frame, text='Backend').grid(row=0, column=0, sticky='w')
        self.can_backend = tk.StringVar(value='peak')
        self.can_backend_cb = ttk.Combobox(self.can_frame, textvariable=self.can_backend, values=['peak'], width=7, state='readonly')
        self.can_backend_cb.grid(row=0, column=1, sticky='w')
        ttk.Label(self.can_frame, text='Baud').grid(row=0, column=2, sticky='w')
        self.can_baud = tk.StringVar(value='500000')
        self.can_baud_entry = ttk.Entry(self.can_frame, textvariable=self.can_baud, width=9)
        self.can_baud_entry.grid(row=0, column=3, sticky='w')
        # Spacer column to push buttons to the right
        try:
            self.can_frame.grid_columnconfigure(7, weight=1)
        except Exception:
            pass
        ttk.Button(self.can_frame, text='Connect', command=self.can_connect).grid(row=0, column=8, padx=4, sticky='e')
        ttk.Button(self.can_frame, text='Disconnect', command=self.can_disconnect).grid(row=0, column=9, sticky='e')
        ttk.Button(self.can_frame, text='Load DBC', command=self.can_load_dbc).grid(row=0, column=10, padx=4, sticky='e')

        # CAN TX
        ttk.Label(self.can_frame, text='ID').grid(row=1, column=0, sticky='w')
        self.can_id = tk.StringVar(value='0x650')
        ttk.Entry(self.can_frame, textvariable=self.can_id, width=9).grid(row=1, column=1, sticky='w')
        ttk.Label(self.can_frame, text='Data (hex)').grid(row=1, column=2, sticky='w')
        self.can_data = tk.StringVar(value='')
        ttk.Entry(self.can_frame, textvariable=self.can_data, width=20).grid(row=1, column=3, sticky='w')
        ttk.Label(self.can_frame, text='Period(ms)').grid(row=1, column=4, sticky='w')
        self.can_period = tk.StringVar(value='1000')
        ttk.Entry(self.can_frame, textvariable=self.can_period, width=8).grid(row=1, column=5, sticky='w')
        self.can_extended = tk.BooleanVar(value=False)
        ttk.Checkbutton(self.can_frame, text='Extended', variable=self.can_extended).grid(row=1, column=6, padx=4, sticky='w')
        # Column 7 is the flexible spacer
        ttk.Button(self.can_frame, text='Start TX', command=self.can_tx_start).grid(row=1, column=8, padx=4, sticky='e')
        ttk.Button(self.can_frame, text='Stop TX', command=self.can_tx_stop).grid(row=1, column=9, sticky='e')

        # LIN controls
        self.lin_frame = ttk.LabelFrame(ctrl, text='LIN Controls', padding=6)
        self.lin_frame.pack(side=tk.LEFT, padx=6)
        # --- Hardware selection combobox ---
        ttk.Label(self.lin_frame, text='Hardware').grid(row=0, column=0, sticky='w')
        self.lin_hw_var = tk.StringVar(value='')
        self.lin_hw_cb = ttk.Combobox(self.lin_frame, textvariable=self.lin_hw_var, values=[], width=18, state='readonly')
        self.lin_hw_cb.grid(row=0, column=1, sticky='w')
        self._populate_lin_hw_combobox()
    # Backend selection removed: only 'peak' supported
        ttk.Label(self.lin_frame, text='Baud').grid(row=0, column=2, sticky='w')
        self.lin_baud = tk.StringVar(value='19200')
        self.lin_baud_entry = ttk.Entry(self.lin_frame, textvariable=self.lin_baud, width=9)
        self.lin_baud_entry.grid(row=0, column=3, sticky='w')
        # Spacer to push action buttons to the right (adjusted columns)
        try:
            self.lin_frame.grid_columnconfigure(7, weight=1)
        except Exception:
            pass
        ttk.Button(self.lin_frame, text='Connect', command=self.lin_connect).grid(row=0, column=8, padx=4, sticky='e')
        ttk.Button(self.lin_frame, text='Disconnect', command=self.lin_disconnect).grid(row=0, column=9, sticky='e')
        # LDF loader
        ttk.Button(self.lin_frame, text='Load LDF', command=self.lin_load_ldf).grid(row=0, column=10, padx=4, sticky='e')
    def _populate_lin_hw_combobox(self):
        """Enumerate LIN hardware using PLinApi and populate the combobox (sample code style)."""
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("PLinApi", os.path.join(LIN_DIR, "peaklin_api", "include", "PLinApi.py"))
            PLinApi_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(PLinApi_mod)
            api = PLinApi_mod.PLinApi()
            if not api.isLoaded():
                self.lin_hw_cb['values'] = ["No hardware found (DLL not loaded)"]
                self.lin_hw_var.set("")
                return
            from ctypes import c_ushort, create_string_buffer
            # Step 1: get count
            count = c_ushort(0)
            dummy_arr = (PLinApi_mod.HLINHW * 0)()
            api.GetAvailableHardware(dummy_arr, 0, count)
            if count.value == 0:
                count = c_ushort(16)
            # Step 2: get handles
            handles = (PLinApi_mod.HLINHW * count.value)()
            buff_size = c_ushort(count.value * 2)
            err = api.GetAvailableHardware(handles, buff_size, count)
            if err != 0 or count.value == 0:
                self.lin_hw_cb['values'] = ["No hardware found"]
                self.lin_hw_var.set("")
                return
            hw_names = []
            self._lin_hw_handle_map = {}
            for i in range(count.value):
                hHw = handles[i]
                name_buf = create_string_buffer(48)
                err2 = api.GetHardwareParam(hHw, PLinApi_mod.TLIN_HARDWAREPARAM_NAME, name_buf, 48)
                if err2 == 0:
                    try:
                        name = name_buf.value.decode(errors='ignore')
                    except Exception:
                        name = str(hHw)
                else:
                    name = f"HW {hHw}"
                hw_names.append(name)
                self._lin_hw_handle_map[name] = hHw
            self.lin_hw_cb['values'] = hw_names
            if hw_names:
                self.lin_hw_var.set(hw_names[0])
        except Exception as e:
            self.lin_hw_cb['values'] = [f"Error: {e}"]
            self.lin_hw_var.set("")

        ttk.Label(self.lin_frame, text='ID').grid(row=1, column=0, sticky='w')
        self.lin_id = tk.StringVar(value='0x11')
        self.lin_id_cb = ttk.Combobox(self.lin_frame, textvariable=self.lin_id, values=[], width=9, state='normal')
        self.lin_id_cb.grid(row=1, column=1, sticky='w')
        ttk.Label(self.lin_frame, text='Data (hex)').grid(row=1, column=2, sticky='w')
        self.lin_data = tk.StringVar(value='')
        self.lin_data_entry = ttk.Entry(self.lin_frame, textvariable=self.lin_data, width=20)
        self.lin_data_entry.grid(row=1, column=3, sticky='w')
        ttk.Label(self.lin_frame, text='Period(ms)').grid(row=1, column=4, sticky='w')
        self.lin_period = tk.StringVar(value='1000')
        self.lin_period_entry = ttk.Entry(self.lin_frame, textvariable=self.lin_period, width=8)
        self.lin_period_entry.grid(row=1, column=5, sticky='w')
        ttk.Label(self.lin_frame, text='Checksum').grid(row=1, column=6, sticky='w')
        self.lin_checksum = tk.StringVar(value='enhanced')
        self.lin_checksum_cb = ttk.Combobox(self.lin_frame, textvariable=self.lin_checksum, values=['classic','enhanced'], width=10, state='readonly')
        self.lin_checksum_cb.grid(row=1, column=7, sticky='w')
        self.lin_start_btn = ttk.Button(self.lin_frame, text='Start TX', command=self.lin_tx_start)
        self.lin_start_btn.grid(row=1, column=8, padx=4, sticky='e')
        ttk.Button(self.lin_frame, text='Stop TX', command=self.lin_tx_stop).grid(row=1, column=9, sticky='e')

        # Frames view
        view = ttk.Frame(self.main_frame, padding=(8, 0, 8, 8))
        view.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        columns = ('time','proto','dir','id_hex','data','src','decoded')
        self.tree = ttk.Treeview(view, columns=columns, show='headings', height=20)
        # Center-align headings (titles)
        # Headings with sort handlers (toggle asc/desc)
        self.tree.heading('time', text='Time', anchor='center', command=lambda: self._sort_tree_by('time'))
        self.tree.heading('proto', text='Proto', anchor='center', command=lambda: self._sort_tree_by('proto'))
        self.tree.heading('dir', text='Dir', anchor='center', command=lambda: self._sort_tree_by('dir'))
        self.tree.heading('id_hex', text='ID', anchor='center', command=lambda: self._sort_tree_by('id_hex'))
        self.tree.heading('data', text='Data', anchor='center', command=lambda: self._sort_tree_by('data'))
        self.tree.heading('src', text='Source', anchor='center')
        self.tree.heading('decoded', text='Decoded', anchor='center')
        # Column alignment: keep Decoded cells left-aligned, others centered
        for c, w in [('time',120),('proto',60),('dir',50),('id_hex',70),('data',300),('src',180),('decoded',260)]:
            anchor = 'w' if c == 'decoded' else 'center'
            self.tree.column(c, width=w, stretch=False, anchor=anchor)
        yscroll = ttk.Scrollbar(view, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscroll=yscroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)
        # Click to toggle expand/collapse on Decoded column
        try:
            self.tree.bind('<Button-1>', self._on_tree_click)
        except Exception:
            pass

        # Placeholder for XCP/UDS sections
        self.placeholder = ttk.Label(self.main_frame, text='Coming soon', foreground='#666')

    def _fit_window_to_main(self) -> None:
        try:
            self.root.update_idletasks()
            req_w = self.main_frame.winfo_reqwidth()
            req_h = self.main_frame.winfo_reqheight()
            # Add small margins and cap to screen size
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            w = min(req_w + 20, sw - 40)
            h = min(req_h + 20, sh - 80)
            if w > 0 and h > 0:
                self.root.geometry(f"{int(w)}x{int(h)}")
        except Exception:
            pass

    def _update_section_ui(self) -> None:
        # Show only the relevant control frame
        # Hide all first
        try:
            self.can_frame.pack_forget()
        except Exception:
            pass

    def _set_lin_tx_controls_enabled(self, enabled: bool) -> None:
        """Enable/disable LIN TX controls. While connected, require LDF to enable.

        - ID combobox is readonly when enabled, disabled otherwise.
        - Data, Period entries and Checksum combobox follow enabled state.
        - Start TX button follows enabled state.
        """
        try:
            if self.lin_id_cb is not None:
                self.lin_id_cb.configure(state=('readonly' if enabled else 'disabled'))
        except Exception:
            pass
        try:
            if self.lin_data_entry is not None:
                self.lin_data_entry.configure(state=('normal' if enabled else 'disabled'))
        except Exception:
            pass
        try:
            if self.lin_period_entry is not None:
                self.lin_period_entry.configure(state=('normal' if enabled else 'disabled'))
        except Exception:
            pass
        try:
            if self.lin_checksum_cb is not None:
                self.lin_checksum_cb.configure(state=('readonly' if enabled else 'disabled'))
        except Exception:
            pass
        try:
            if self.lin_start_btn is not None:
                self.lin_start_btn.configure(state=('normal' if enabled else 'disabled'))
        except Exception:
            pass

    # ----- Tree sorting -----
    def _sort_tree_by(self, column: str, reverse: Optional[bool] = None, _reapply: bool = False) -> None:
        try:
            # Determine direction
            if reverse is None and not _reapply:
                cur = self._tree_sort_reverse.get(column, False)
                reverse = (not cur)
            elif reverse is None:
                reverse = self._tree_sort_reverse.get(column, False)
            # Build key function per column
            def key_func(iid: str):
                try:
                    val = self.tree.set(iid, column)
                except Exception:
                    val = ''
                if column == 'time':
                    # '12.345s' or 'HH:MM:SS'
                    try:
                        if isinstance(val, str) and val.endswith('s'):
                            return float(val[:-1])
                        if isinstance(val, str) and ':' in val:
                            parts = [int(p) for p in val.split(':')]
                            while len(parts) < 3:
                                parts.insert(0, 0)
                            h, m, s = parts[-3], parts[-2], parts[-1]
                            return h*3600 + m*60 + s
                    except Exception:
                        return 0.0
                    return 0.0
                if column == 'id_hex':
                    try:
                        return int(str(val), 0)
                    except Exception:
                        return 0
                if column == 'data':
                    try:
                        s = str(val).strip()
                        ln = 0 if not s else max(0, len([x for x in s.split() if x]))
                        return (ln, s)
                    except Exception:
                        return (0, '')
                # proto, dir, default
                try:
                    return str(val)
                except Exception:
                    return ''
            # Get all top-level parent items (exclude detail rows) and sort
            top_level = []
            detail_tag = 'detail'
            all_iids = list(self.tree.get_children(''))
            # Build a mapping: parent_iid -> [detail_iid, ...]
            parent_to_details = {}
            for iid in all_iids:
                tags = tuple(self.tree.item(iid, 'tags') or ())
                if detail_tag in tags:
                    continue
                top_level.append(iid)
                # Collect detail rows for this parent (if any)
                cmap = (self._signal_rows_by_parent or {}).get(iid) or {}
                # Only include detail rows that are currently present in the tree
                parent_to_details[iid] = [cid for cid in list(cmap.values()) if cid in all_iids]
            top_level.sort(key=key_func, reverse=bool(reverse))
            # Reorder: move parent, then its detail rows, as a block
            pos = 0
            for parent_iid in top_level:
                try:
                    self.tree.move(parent_iid, '', pos)
                except Exception:
                    pass
                pos += 1
                for child_iid in parent_to_details.get(parent_iid, []):
                    try:
                        self.tree.move(child_iid, '', pos)
                    except Exception:
                        pass
                    pos += 1
            # Update state and heading indicators
            self._tree_sort_active = column
            self._tree_sort_reverse[column] = bool(reverse)
            try:
                # Simple arrow indicator in heading text for active column
                arrows = {'asc': '▲', 'desc': '▼'}
                for col, label in [('time','Time'),('proto','Proto'),('dir','Dir'),('id_hex','ID'),('data','Data'),('src','Source'),('decoded','Decoded')]:
                    txt = label
                    if col == column:
                        txt = f"{label} {arrows['desc' if reverse else 'asc']}"
                    self.tree.heading(col, text=txt)
            except Exception:
                pass
        except Exception:
            pass
        try:
            self.lin_frame.pack_forget()
        except Exception:
            pass
        try:
            self.placeholder.pack_forget()
        except Exception:
            pass

        if self.current_section == 'CAN':
            self.can_frame.pack(side=tk.LEFT, padx=6)
        elif self.current_section == 'LIN':
            self.lin_frame.pack(side=tk.LEFT, padx=6)
        else:
            # XCP/UDS placeholder
            self.placeholder.pack(side=tk.TOP, pady=12)

    def _monitor_peak_proc(self, proto: str, proc) -> None:
        """Background monitor for PEAK subprocess stderr and liveness.

        - Collects a small tail of stderr for diagnostics.
        - Updates RUN/STOP flags when the process exits.
        - Shows an error dialog if the process terminates abnormally.
        """
        last_lines: list[str] = []
        try:
            if proc and proc.stderr is not None:
                for raw in iter(proc.stderr.readline, ''):
                    line = raw.rstrip('\n').rstrip('\r')
                    if line:
                        last_lines.append(line)
                        if len(last_lines) > 10:
                            last_lines.pop(0)
                    if proc.poll() is not None:
                        break
        except Exception:
            # Ignore stderr read issues (pipes closed, encoding, etc.)
            pass

        # Check exit code
        rc = None
        try:
            rc = proc.poll() if proc else 0
        except Exception:
            rc = None

        # Flip RUN flags off on exit
        try:
            if proto.upper() == 'CAN':
                self.peak_can_running = False
            elif proto.upper() == 'LIN':
                self.peak_lin_running = False
        except Exception:
            pass

        # Notify on abnormal termination (suppress during app shutdown)
        try:
            suppress_lin = (proto.upper() == 'LIN' and getattr(self, '_suppress_peak_lin_error', False))
            if (rc is not None) and (rc != 0) and (not getattr(self, 'shutting_down', False)) and (not suppress_lin):
                from tkinter import messagebox
                msg = f"{proto} PEAK process exited with code {rc}."
                if last_lines:
                    tail = "\n".join(last_lines[-5:])
                    msg += f"\n\n(stderr tail)\n{tail}"
                messagebox.showerror(proto, msg)
        except Exception:
            pass
        finally:
            if proto.upper() == 'LIN':
                # Clear suppression flag after handling
                try:
                    self._suppress_peak_lin_error = False
                except Exception:
                    pass

    # --- helpers: dynamic home image resize ---
    def _on_home_left_resize(self, event=None) -> None:
        if not _PIL_OK:
            return
        src = getattr(self, '_home_img_src', None)
        lbl = getattr(self, '_home_img_label', None)
        if src is None or lbl is None:
            return
        try:
            # Prefer event-provided size; fallback to widget size
            w = int(event.width) if event and getattr(event, 'width', 0) else lbl.master.winfo_width()
            h = int(event.height) if event and getattr(event, 'height', 0) else lbl.master.winfo_height()
        except Exception:
            w = lbl.master.winfo_width()
            h = lbl.master.winfo_height()
        # Guard against tiny or invalid sizes
        if not w or not h or w < 10 or h < 10:
            return
        # Compute contain-fit while preserving aspect ratio, with sensible clamps
        # 1) never upscale beyond original (<=1.0)
        # 2) clamp to a maximum visual size to avoid looking oversized
        # 3) apply an additional shrink factor to match the desired visual balance
        MAX_W, MAX_H = 880, 460  # was 1100x600; make the image noticeably smaller
        sx = min(w, MAX_W) / max(1, src.width)
        sy = min(h, MAX_H) / max(1, src.height)
        base = min(sx, sy, 1.0)
        SHRINK = 0.82  # additional reduction to create whitespace around the image
        s = max(0.1, base * SHRINK)
        new_w = max(1, int(src.width * s))
        new_h = max(1, int(src.height * s))
        last = getattr(self, '_home_img_last_size', (0, 0))
        if (new_w, new_h) == last:
            return
        try:
            img = src.resize((new_w, new_h), Image.LANCZOS)
            self._home_img = ImageTk.PhotoImage(img)
            lbl.configure(image=self._home_img)
            self._home_img_last_size = (new_w, new_h)
        except Exception:
            pass

    # Removed unused helpers (_start_sources, _lock_window_size)

    def _pump_timer(self) -> None:
        # Pull up to N frames per tick to keep UI responsive
        N = 50
        for _ in range(N):
            try:
                frame: BusFrame = self.shared_queue.get_nowait()
            except queue.Empty:
                break
            # Show frames only when the corresponding backend is connected
            try:
                if frame.proto == 'CAN' and (can_connected_backend is None):
                    continue
                if frame.proto == 'LIN' and (lin_connected_backend is None):
                    continue
            except Exception:
                pass
            with active_tx_lock:
                is_tx = (frame.proto, frame.can_id) in active_tx_ids
            # Track last RX payload for expand-on-click
            try:
                if frame.direction == 'RX' and frame.payload:
                    bpay = bytes(frame.payload)
                    self._last_rx_payload_by_key[(frame.proto, frame.can_id)] = bpay
                    # Maintain LIN-specific cache for refresh logic
                    if frame.proto == 'LIN':
                        self._last_rx_payload_by_id[frame.can_id] = bpay
            except Exception:
                pass
            # Time column: if Start TX was pressed for this proto, show elapsed seconds since then; else show wall time
            now = time.time()
            base = self.time_zero_can if frame.proto == 'CAN' else (self.time_zero_lin if frame.proto == 'LIN' else None)
            if base is not None:
                ts = f"{max(0.0, now - base):.3f}s"
            else:
                ts = time.strftime('%H:%M:%S', time.localtime(now))
            id_hex = f"0x{frame.can_id:03X}" if frame.proto == 'CAN' else f"0x{frame.can_id:02X}"
            # Source label: if LIN backend is PEAK, show 'PEAK' instead of socket address for clarity
            src_label = frame.src_addr
            try:
                if frame.proto == 'LIN' and (lin_connected_backend == 'peak'):
                    src_label = 'PEAK'
            except Exception:
                pass
            # Show both CAN and LIN frames regardless of current section
            # Data: uppercase hex, spaced per byte (e.g., 'EA 00 FD FF ...')
            try:
                data_hex = ' '.join(f'{b:02X}' for b in bytes(frame.payload))
            except Exception:
                data_hex = ''
            decoded_txt = self._decoded_text(frame)
            # Expanded prefix state for this row
            try:
                expanded = False
                existing_iid = self.row_index.get((frame.proto, frame.can_id))
                if existing_iid:
                    expanded = existing_iid in getattr(self, '_expanded_rows', set())
            except Exception:
                expanded = False
            decoded_show = f"{'[-]' if expanded else '[+]'} {decoded_txt}" if decoded_txt else ("[-]" if expanded else "[+]")
            values = (ts, frame.proto, 'TX' if is_tx else frame.direction, id_hex, data_hex, src_label, decoded_show)
            key = (frame.proto, frame.can_id)
            iid = self.row_index.get(key)
            if iid:
                try:
                    self.tree.item(iid, values=values)
                except Exception:
                    pass
            else:
                try:
                    iid = self.tree.insert('', 'end', values=values)
                    self.row_index[key] = iid
                    # reverse mapping for click handling
                    try:
                        self.row_key_by_iid[iid] = key
                    except Exception:
                        self.row_key_by_iid = {iid: key}
                except Exception:
                    pass
            # Update expandable children with signal states (if available)
            try:
                self._update_decoded_children(iid, frame)
            except Exception:
                pass
            # Update signal histories for plotting
            try:
                self._update_signal_histories(frame, now)
            except Exception:
                pass
            # Increment RX counters (count only genuine RX frames)
            try:
                if (not is_tx) and frame.direction == 'RX' and (frame.proto in self.rx_counts):
                    self.rx_counts[frame.proto] += 1
            except Exception:
                pass
        # Update status text
        try:
            status = f"RX CAN: {self.rx_counts.get('CAN',0)} | LIN: {self.rx_counts.get('LIN',0)}"
            if can_connected_backend == 'peak':
                alive = (self.peak_can_running and (rx_proc_can_peak is not None) and (rx_proc_can_peak.poll() is None))
                status += f" | PEAK CAN: {'RUN' if alive else 'STOP'}"
            if lin_connected_backend == 'peak':
                alive = (self.peak_lin_running and (rx_proc_lin_peak is not None) and (rx_proc_lin_peak.poll() is None))
                status += f" | PEAK LIN: {'RUN' if alive else 'STOP'}"
            # Show LDF/DBC status
            if self.ldf_path:
                import os as _os
                status += f" | LDF: {_os.path.basename(self.ldf_path)}"
            if self.dbc_path:
                import os as _os
                status += f" | DBC: {_os.path.basename(self.dbc_path)}"
            self.rx_status_var.set(status)
        except Exception:
            pass
        self.root.after(100, self._pump_timer)
        # Reapply active sort after updates to keep order stable
        try:
            if getattr(self, '_tree_sort_active', None):
                self._sort_tree_by(self._tree_sort_active, _reapply=True)
        except Exception:
            pass

    def _parse_numeric_value(self, proto: str, can_id: int, sig_name: str, value_str: str) -> Optional[float]:
        """Best-effort parse of a numeric value from a displayed signal value.

        - Try to parse a float present in the string.
        - If not found, for LIN try mapping label->number from LDF logical.
        - For CAN try mapping label->number from DBC choices.
        Returns None if not numeric.
        """
        try:
            # Fast path: any number in the string
            m = re.search(r"[-+]?\d+(?:\.\d+)?", value_str)
            if m:
                return float(m.group(0))
        except Exception:
            pass
        if proto == 'LIN':
            try:
                info = self._ldf_get_representation_info(sig_name)
                logical = info.get('logical') if isinstance(info, dict) else None
                if isinstance(logical, dict):
                    for k, lbl in logical.items():
                        if str(lbl).strip() == str(value_str).strip():
                            try:
                                return float(k)
                            except Exception:
                                return None
            except Exception:
                pass
        if proto == 'CAN':
            try:
                ch = (self._dbc_signal_choices or {}).get((can_id, sig_name), {})
                for k, lbl in ch.items():
                    if str(lbl).strip() == str(value_str).strip():
                        try:
                            return float(k)
                        except Exception:
                            return None
            except Exception:
                pass
        return None

    def _update_signal_histories(self, frame: BusFrame, now_ts: float) -> None:
        """Decode signals for the frame and append numeric values to history if possible."""
        try:
            # PATCH: Record both RX and TX frames for graphing
            if frame.proto == 'LIN':
                sigs = self._get_signals_for_lin(frame.can_id, bytes(frame.payload))
            elif frame.proto == 'CAN':
                sigs = self._get_signals_for_can(frame.can_id, bytes(frame.payload))
            else:
                return
        except Exception:
            return
        if not sigs:
            return
        # Only record RX and TX frames (ignore other directions if any)
        if frame.direction not in ('RX', 'TX'):
            return
        for (nm, sval) in sigs:
            try:
                num = self._parse_numeric_value(frame.proto, frame.can_id, nm, sval)
                if num is None:
                    continue
                key = (frame.proto, frame.can_id, nm)
                hist = self._signal_history.get(key)
                if hist is None:
                    hist = []
                    self._signal_history[key] = hist
                hist.append((now_ts, float(num)))
                # Trim history to last 2000 points
                if len(hist) > 2000:
                    del hist[:-2000]
            except Exception:
                continue

    def lin_load_ldf(self) -> None:
        """Load an LDF (LIN Description File) to aid future decoding.

        Minimal implementation: stores path and content; decoding is optional.
        We intentionally avoid strict parsing to keep this feature robust without extra deps.
        """
        try:
            path = filedialog.askopenfilename(
                title='Select LDF file',
                filetypes=[('LIN Description File','*.ldf'), ('All files','*.*')]
            )
        except Exception:
            path = ''
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                text = f.read()
        except Exception as e:
            messagebox.showerror('LIN', f'LDF load failed: {e}')
            return
        self.ldf_path = path
        self.ldf_text = text
        # Build minimal ID->FrameName map
        try:
            self._parse_ldf_basic()
        except Exception:
            pass
        # After parsing, derive allowed LIN IDs and expected DLC from the loaded LDF
        try:
            frames_map = getattr(self, 'ldf_frames_by_id', {}) or {}
            dlc_map = getattr(self, '_ldf_dlc_by_id', {}) or {}
            allowed = set(int(k) for k in frames_map.keys())
            # Update module-level filters used by the UDP receiver
            try:
                global LIN_ALLOWED_IDS, LIN_EXPECTED_DLC
                LIN_ALLOWED_IDS = allowed if allowed else LIN_ALLOWED_IDS
                # Build expected DLC dict only for entries that have a valid integer dlc
                new_dlc = {}
                for k, v in dlc_map.items():
                    try:
                        iv = int(v)
                        new_dlc[int(k)] = max(0, min(8, iv))
                    except Exception:
                        continue
                if new_dlc:
                    LIN_EXPECTED_DLC = new_dlc
            except Exception:
                pass
            # Populate TX-eligible IDs (publisher == master) into the LIN ID combobox
            try:
                tx_ids = list(getattr(self, '_ldf_tx_ids', []) or [])
                # Fallback to all known IDs if publisher info could not be parsed
                if not tx_ids:
                    tx_ids = sorted(int(i) & 0x3F for i in frames_map.keys())
                # Update combobox values with hex IDs
                if self.lin_id_cb is not None:
                    values = [f"0x{fid:02X}" for fid in tx_ids]
                    try:
                        self.lin_id_cb.configure(values=values)
                    except Exception:
                        self.lin_id_cb['values'] = values  # type: ignore
                    # If current selection not in the list, set to first
                    try:
                        cur = self.lin_id.get().strip()
                        cur_val = int(cur, 0) & 0x3F
                    except Exception:
                        cur_val = None  # type: ignore
                    if (cur_val is None) or (cur_val not in [i for i in tx_ids]):
                        if values:
                            self.lin_id.set(values[0])
                # Enable TX controls now that LDF is present (when connected)
                if (globals().get('lin_connected_backend', None) is not None):
                    self._set_lin_tx_controls_enabled(True)
            except Exception:
                pass
        except Exception:
            pass
        # Attempt to prepare advanced decoder if available (optional, best-effort)
        try:
            self._prepare_ldf_advanced()
        except Exception:
            # keep basic mapping only
            pass
        # Optional: clear decoded column cache or refresh UI (kept simple)
        messagebox.showinfo('LIN', f'LDF loaded: {os.path.basename(path)}')
        # Optionally collapse all rows on new LDF to avoid stale details
        try:
            self._expanded_rows.clear()
            for parent_iid, cmap in list(self._signal_rows_by_parent.items()):
                for child in list(cmap.values()):
                    try:
                        self.tree.delete(child)
                    except Exception:
                        pass
                self._signal_rows_by_parent[parent_iid] = {}
        except Exception:
            pass

    def can_load_dbc(self) -> None:
        """Load a DBC (CAN database) to aid decoding.

        Minimal parsing to map CAN ID -> FrameName and signals. If cantools is available,
        an advanced decoder is prepared automatically.
        """
        try:
            path = filedialog.askopenfilename(
                title='Select DBC file',
                filetypes=[('DBC File','*.dbc'), ('All files','*.*')]
            )
        except Exception:
            path = ''
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                text = f.read()
        except Exception as e:
            messagebox.showerror('CAN', f'DBC load failed: {e}')
            return
        self.dbc_path = path
        self.dbc_text = text
        try:
            self._parse_dbc_basic()
        except Exception:
            pass
        try:
            self._prepare_dbc_advanced()
        except Exception:
            pass
        messagebox.showinfo('CAN', f'DBC loaded: {os.path.basename(path)}')
        # Collapse existing expansions to avoid stale details
        try:
            self._expanded_rows.clear()
            for parent_iid, cmap in list(self._signal_rows_by_parent.items()):
                for child in list(cmap.values()):
                    try:
                        self.tree.delete(child)
                    except Exception:
                        pass
                self._signal_rows_by_parent[parent_iid] = {}
        except Exception:
            pass

    def _parse_dbc_basic(self) -> None:
        """Parse a minimal subset of DBC to map CAN ID -> Frame Name and signals.

        Supports typical DBC layout:
          - BO_ <id> <name>: <dlc> <transmitter>
          - SG_ <name> : <start>|<length>@<byteorder><sign> (<factor>,<offset>) [min|max] "unit" <recvs>
          - VAL_ <id> <signal> <val> "label" ... ;
        We build:
          - self.dbc_frames_by_id: id -> name
          - self._dbc_basic_signals_by_id: id -> [ {name,start,length,byte_order,is_signed,factor,offset,unit,choices}, ... ]
        Note: Motorola (big-endian) extraction is not implemented in the basic path; these signals
        will display '?' unless cantools is available.
        """
        txt = self.dbc_text or ''
        frames: dict[int, str] = {}
        sigs_by_id: dict[int, list[dict]] = {}
        choices: dict[tuple[int, str], dict[int, str]] = {}
        lines = txt.splitlines()
        cur_id: Optional[int] = None
        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            m_bo = re.match(r"BO_\s+(\d+)\s+([A-Za-z0-9_]+)\s*:\s*(\d+)", line)
            if m_bo:
                try:
                    cid = int(m_bo.group(1)) & 0x7FF
                    name = m_bo.group(2)
                    frames[cid] = name
                    cur_id = cid
                    if cid not in sigs_by_id:
                        sigs_by_id[cid] = []
                except Exception:
                    pass
                continue
            if line.startswith('SG_'):
                # Favor parsing using tolerant regex (some fields optional)
                m_sg = re.match(r"SG_\s+([A-Za-z0-9_]+)\s*:\s*(\d+)\|(\d+)@([01])([+-])\s*\(([-\d\.eE]+)\s*,\s*([-\d\.eE]+)\)\s*\[[^\]]*\]\s*\"([^\"]*)\"", line)
                if not m_sg:
                    continue
                try:
                    sname = m_sg.group(1)
                    start = int(m_sg.group(2))
                    length = int(m_sg.group(3))
                    byteorder = int(m_sg.group(4))  # 1=intel, 0=motorola
                    is_signed = (m_sg.group(5) == '-')
                    factor = float(m_sg.group(6))
                    offset = float(m_sg.group(7))
                    unit = m_sg.group(8)
                    if cur_id is not None:
                        sigs_by_id.setdefault(cur_id, []).append({
                            'name': sname,
                            'start': start,
                            'length': length,
                            'byteorder': byteorder,
                            'signed': is_signed,
                            'factor': factor,
                            'offset': offset,
                            'unit': unit,
                        })
                except Exception:
                    pass
                continue
            m_val = re.match(r"VAL_\s+(\d+)\s+([A-Za-z0-9_]+)\s+(.*);", line)
            if m_val:
                try:
                    cid = int(m_val.group(1)) & 0x7FF
                    sname = m_val.group(2)
                    rest = m_val.group(3).strip()
                    # Parse pairs: <num> "label"
                    ch: dict[int, str] = {}
                    for mm in re.finditer(r"(-?\d+)\s+\"([^\"]*)\"", rest):
                        try:
                            ch[int(mm.group(1))] = mm.group(2)
                        except Exception:
                            pass
                    if ch:
                        choices[(cid, sname)] = ch
                except Exception:
                    pass
        # Attach choices into signal specs
        for cid, lst in sigs_by_id.items():
            for s in lst:
                s['choices'] = choices.get((cid, s['name']), {})
        self.dbc_frames_by_id = frames
        self._dbc_basic_signals_by_id = sigs_by_id
        self._dbc_signal_choices = choices

    def _prepare_dbc_advanced(self) -> None:
        """If cantools is available, prepare an advanced decoder map."""
        self._dbc_advanced_decoder = None
        self._dbc_id_to_message = None
        try:
            import cantools  # type: ignore
        except Exception:
            return
        try:
            db = cantools.database.load_string(self.dbc_text, 'dbc')
            id_to_msg = {}
            for msg in getattr(db, 'messages', []) or []:
                try:
                    id_to_msg[int(getattr(msg, 'frame_id', 0)) & 0x7FF] = msg
                except Exception:
                    pass
            self._dbc_id_to_message = id_to_msg
            def adv_decode(cid: int, payload: bytes) -> str | None:
                msg = id_to_msg.get(cid)
                if not msg:
                    return None
                try:
                    try:
                        data = msg.decode(bytes(payload), decode_choices=True)  # type: ignore
                    except Exception:
                        data = msg.decode(bytes(payload))  # type: ignore
                    # Compose summary
                    parts = [f"{k}={v}" for k, v in data.items()]
                    if parts:
                        return f"{getattr(msg,'name','Message')} | " + ', '.join(parts)
                except Exception:
                    pass
                return getattr(msg, 'name', None)
            self._dbc_advanced_decoder = adv_decode
        except Exception:
            self._dbc_advanced_decoder = None

    def _get_signals_for_can(self, can_id: int, payload: bytes) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        # Prefer advanced
        try:
            id_map = self._dbc_id_to_message
        except Exception:
            id_map = None
        if id_map:
            try:
                msg = id_map.get(can_id)
            except Exception:
                msg = None
            if msg is not None:
                try:
                    try:
                        data = msg.decode(bytes(payload), decode_choices=True)  # type: ignore
                    except Exception:
                        data = msg.decode(bytes(payload))  # type: ignore
                    for k, v in data.items():
                        sval = self._format_signal_value(k, v)
                        out.append((k, sval))
                    return out
                except Exception:
                    pass
        # Fallback: basic signals
        specs = (self._dbc_basic_signals_by_id or {}).get(can_id) or []
        for s in specs:
            name = s.get('name', 'SIG')
            try:
                bo = int(s.get('byteorder', 1))
                start = int(s.get('start', 0))
                length = int(s.get('length', 1))
                factor = float(s.get('factor', 1.0))
                offset = float(s.get('offset', 0.0))
                unit = str(s.get('unit', '') or '')
                raw = None
                if bo == 1:
                    raw = self._extract_bits_le(payload, start, length)
                else:
                    # Motorola in basic path not supported; show '?' unless length==1 then attempt bit
                    raw = None
                if raw is None:
                    out.append((name, '?'))
                    continue
                # Scale/offset
                phys = raw * factor + offset
                # If choices exist, prefer them for integer/raw representation
                ch = (self._dbc_signal_choices or {}).get((can_id, name), {})
                if ch and isinstance(raw, int) and raw in ch:
                    out.append((name, ch.get(raw, str(raw))))
                    continue
                # Else show physical value with unit
                if abs(phys - round(phys)) < 1e-6:
                    sval = f"{int(round(phys))}"
                else:
                    sval = f"{phys:.3f}".rstrip('0').rstrip('.')
                sval = f"{sval} {unit}".rstrip() if unit else sval
                out.append((name, sval))
            except Exception:
                out.append((name, '?'))
        return out
    def _parse_ldf_basic(self) -> None:
        """Parse a minimal subset of LDF to map LIN ID -> Frame Name.

        Supports typical LDF layout:
        - Global Signals { SignalName: length, init, publisher, subscriber ; ... }
        - Frames { FrameName: id, publisher, dlc { SignalRef, startbit ; ... } }
        We build:
          - self.ldf_frames_by_id: id6 -> FrameName
          - self._ldf_basic_signals_by_id: id6 -> [(signalName, startBit, lengthBits), ...]
        """
        txt = self.ldf_text or ''
        # Strip common comment styles to be robust across LDF variants
        try:
            txt = re.sub(r"/\*.*?\*/", "", txt, flags=re.DOTALL)
            txt = re.sub(r"//.*", "", txt)
        except Exception:
            pass
        # 1) Parse global Signals lengths
        signal_len: dict[str, int] = {}
        try:
            sm = re.search(r"\bSignals\s*\{(.*?)\}\s*", txt, re.IGNORECASE | re.DOTALL)
            if sm:
                sbody = sm.group(1)
                entries = [e.strip() for e in sbody.split(';') if e.strip()]
                for e in entries:
                    # Pattern: Name: length, init, publisher, subscriber
                    m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(\d+)\s*,", e)
                    if not m:
                        continue
                    nm = m.group(1)
                    ln = int(m.group(2))
                    signal_len[nm] = ln
        except Exception:
            pass
        # 1b) Parse Nodes to identify Master node name (for TX eligibility)
        master_node: Optional[str] = None
        try:
            nm = re.search(r"\bNodes\s*\{(.*?)\}", txt, re.IGNORECASE | re.DOTALL)
            if nm:
                nbody = nm.group(1)
                mm = re.search(r"\bMaster\s*:\s*([A-Za-z_][A-Za-z0-9_]*)", nbody, re.IGNORECASE)
                if mm:
                    master_node = mm.group(1)
        except Exception:
            master_node = None
        # 2) Parse Frames blocks (iterate across whole text to avoid brace-nesting issues)
        frames_by_id: dict[int, str] = {}
        dlc_by_id: dict[int, int] = {}
        publishers_by_id: dict[int, str] = {}
        basic_signals: dict[int, list[tuple[str,int,int]]] = {}
        try:
            fpat = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([^,;]+)\s*,\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*(\d+)\s*\{(.*?)\}", re.IGNORECASE | re.DOTALL)
            for mm in fpat.finditer(txt):
                fname = mm.group(1)
                sid = mm.group(2).strip()
                pub = mm.group(3).strip()
                try:
                    dlc_val = int(mm.group(4))
                except Exception:
                    dlc_val = None  # type: ignore
                inner = mm.group(5)
                try:
                    fid = int(sid, 0) & 0x3F
                except Exception:
                    try:
                        fid = int(sid.replace('"',''), 0) & 0x3F
                    except Exception:
                        continue
                frames_by_id[fid] = fname
                publishers_by_id[fid] = pub
                if isinstance(dlc_val, int):
                    dlc_by_id[fid] = max(0, min(8, dlc_val))
                lst: list[tuple[str,int,int]] = []
                for line in inner.split(';'):
                    line = line.strip()
                    if not line:
                        continue
                    m2 = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*,\s*(\d+)", line)
                    if not m2:
                        continue
                    sname = m2.group(1)
                    sstart = int(m2.group(2))
                    slen = signal_len.get(sname, 8)
                    lst.append((sname, sstart, slen))
                if lst:
                    basic_signals[fid] = lst
        except Exception:
            pass
        # 3) Parse Signal_encoding_types and Signal_representation for label mapping
        rep_types: dict[str, dict] = {}
        sig_to_type: dict[str, str] = {}
        try:
            # Parse types block with balanced braces to avoid early termination
            m_types = re.search(r"\bSignal_encoding_types\s*\{", txt, re.IGNORECASE)
            if m_types:
                start = m_types.end()  # position after '{'
                depth = 1
                i = start
                while i < len(txt) and depth > 0:
                    ch = txt[i]
                    if ch == '{':
                        depth += 1
                    elif ch == '}':
                        depth -= 1
                    i += 1
                tbody = txt[start:i-1] if depth == 0 else ''
                if tbody:
                    # Find each type block: Name { ... }
                    tpat = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\{(.*?)\}", re.IGNORECASE | re.DOTALL)
                    for tm in tpat.finditer(tbody):
                        tname = tm.group(1)
                        tinner = tm.group(2)
                        info: dict = {'logical': {}, 'physical': None}
                        for line in tinner.split(';'):
                            line = line.strip()
                            if not line:
                                continue
                            lm = re.match(r"logical_value\s*,\s*(\d+)\s*,\s*\"([^\"]*)\"", line, re.IGNORECASE)
                            if lm:
                                try:
                                    info['logical'][int(lm.group(1))] = lm.group(2)
                                except Exception:
                                    pass
                                continue
                            pm = re.match(r"physical_value\s*,\s*([-\d\.]+)\s*,\s*([-\d\.]+)\s*,\s*([-\d\.]+)\s*,\s*([-\d\.]+)\s*,\s*\"([^\"]*)\"", line, re.IGNORECASE)
                            if pm:
                                try:
                                    info['physical'] = {
                                        'min': float(pm.group(1)),
                                        'max': float(pm.group(2)),
                                        'scale': float(pm.group(3)),
                                        'offset': float(pm.group(4)),
                                        'name': pm.group(5),
                                    }
                                except Exception:
                                    info['physical'] = None
                                continue
                        rep_types[tname] = info
            # Parse representation mapping (single-level block)
            m_rep = re.search(r"\bSignal_representation\s*\{(.*?)\}", txt, re.IGNORECASE | re.DOTALL)
            if m_rep:
                rbody = m_rep.group(1)
                for line in rbody.split(';'):
                    line = line.strip()
                    if not line:
                        continue
                    # LDF syntax: TypeName : SignalA, SignalB, ...
                    rm = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.+)$", line)
                    if not rm:
                        continue
                    type_name = rm.group(1)
                    rhs = rm.group(2)
                    # Split by commas and extract valid signal identifiers
                    for tok in rhs.split(','):
                        nm = tok.strip()
                        if not nm:
                            continue
                        mname = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)$", nm)
                        if not mname:
                            continue
                        sig_to_type[mname.group(1)] = type_name
        except Exception:
            pass
        self.ldf_frames_by_id = frames_by_id
        self._ldf_dlc_by_id = dlc_by_id
        self._ldf_basic_signals_by_id = basic_signals
        self._ldf_representation_types = rep_types
        self._ldf_signal_to_type = sig_to_type
        # Store publishers and master, compute TX-eligible IDs (publisher == master)
        self._ldf_publishers_by_id = publishers_by_id
        self._ldf_master_node = master_node
        try:
            tx_ids: list[int] = []
            if publishers_by_id:
                # match exact publisher to master node (case-insensitive), or literal 'Master'
                mn = (master_node or '').lower()
                for fid, pub in publishers_by_id.items():
                    p = (pub or '').lower()
                    if (mn and p == mn) or (p == 'master'):
                        tx_ids.append(int(fid) & 0x3F)
            self._ldf_tx_ids = sorted(set(tx_ids))
        except Exception:
            self._ldf_tx_ids = []

    def _prepare_ldf_advanced(self) -> None:
        """Best-effort hook for advanced decoding if an LDF parser library is available.

        If not available, this is a no-op. We keep a callable in self._ldf_advanced_decoder
        that returns a human-readable string from (lin_id, payload) or None.
        """
        # Reset
        self._ldf_advanced_decoder = None
        # Try common package names lazily; if any works, wrap a small adapter.
        try:
            import ldfparser  # type: ignore
        except Exception:
            ldfparser = None  # type: ignore
        if not ldfparser:
            return
        # Try to parse using ldfparser; API may vary, so use defensive try/except.
        try:
            # Hypothetical API sketch (will only work if lib matches):
            # model = ldfparser.parse_string(self.ldf_text)
            # Build map from id->frame model once, and create a small decoder.
            parse_fn = getattr(ldfparser, 'parse_string', None) or getattr(ldfparser, 'parse', None)
            if not parse_fn:
                return
            model = parse_fn(self.ldf_text)
            # Build a quick lookup by protected ID (6-bit)
            id_to_frame = {}
            for fr in getattr(model, 'frames', []) or []:
                try:
                    fid = int(getattr(fr, 'id', 0)) & 0x3F
                    id_to_frame[fid] = fr
                except Exception:
                    pass
            # store for structured signal decoding
            self._ldf_id_to_frame = id_to_frame
            def adv_decode(fid: int, payload: bytes) -> str | None:
                fr = id_to_frame.get(fid)
                if not fr:
                    return None
                # If library offers signal decoding, try it; else show frame name
                try:
                    sigs = getattr(fr, 'signals', None)
                    if sigs:
                        parts = []
                        for s in sigs:
                            sname = getattr(s, 'name', 'SIG')
                            # Attempt a generic 'extract' if exists
                            extractor = getattr(s, 'extract', None)
                            if callable(extractor):
                                try:
                                    val = extractor(payload)
                                    parts.append(f"{sname}={val}")
                                except Exception:
                                    parts.append(sname)
                            else:
                                parts.append(sname)
                        if parts:
                            return f"{getattr(fr,'name','Frame')} | " + ', '.join(parts)
                except Exception:
                    pass
                # fallback to frame name only
                return getattr(fr, 'name', None)
            self._ldf_advanced_decoder = adv_decode
        except Exception:
            # advanced unavailable; keep None
            self._ldf_advanced_decoder = None

    def _get_signals_for_lin(self, lin_id: int, payload: bytes) -> list[tuple[str, str]]:
        """Return list of (signalName, valueStr) for a LIN frame using advanced LDF, if available."""
        out: list[tuple[str, str]] = []
        try:
            id_map = self._ldf_id_to_frame
        except Exception:
            id_map = None
        if not id_map:
            # fallback to basic signals if available
            try:
                basics = getattr(self, '_ldf_basic_signals_by_id', None)
            except Exception:
                basics = None
            if not basics:
                return out
            specs = basics.get(lin_id) or []
            for (sname, start, length) in specs:
                try:
                    val = self._extract_bits_le(payload, start, length)
                    # Apply label/physical representation if available
                    sval = self._format_signal_value(sname, val)
                    out.append((sname, sval))
                except Exception:
                    out.append((sname, '?'))
            return out
        try:
            fr = id_map.get(lin_id)
        except Exception:
            fr = None
        if not fr:
            return out
        # Attempt to iterate signals and extract values
        try:
            sigs = getattr(fr, 'signals', None)
            if not sigs:
                return out
            for s in sigs:
                try:
                    sname = getattr(s, 'name', 'SIG')
                    extractor = getattr(s, 'extract', None)
                    if callable(extractor):
                        try:
                            val = extractor(payload)
                            sval = self._format_signal_value(str(sname), val)
                            out.append((str(sname), sval))
                        except Exception:
                            out.append((str(sname), '?'))
                    else:
                        out.append((str(sname), ''))
                except Exception:
                    continue
        except Exception:
            pass
        return out

    def _update_decoded_children(self, parent_iid: str, frame: BusFrame) -> None:
        """Insert/update flat 'detail' rows below parent to show signals without changing columns order."""
        if frame.proto not in ('LIN', 'CAN'):
            return
        # Check expansion state
        expanded = parent_iid in getattr(self, '_expanded_rows', set())
        # Ensure mapping for this parent
        children_map = self._signal_rows_by_parent.get(parent_iid)
        if children_map is None:
            children_map = {}
            self._signal_rows_by_parent[parent_iid] = children_map
        # If not expanded, remove any existing detail rows
        if not expanded:
            for child_iid in list(children_map.values()):
                try:
                    self.tree.delete(child_iid)
                except Exception:
                    pass
            self._signal_rows_by_parent[parent_iid] = {}
            return
        # Expanded: get signals for appropriate protocol
        try:
            if frame.proto == 'LIN':
                sigs = self._get_signals_for_lin(frame.can_id, bytes(frame.payload))
            else:
                sigs = self._get_signals_for_can(frame.can_id, bytes(frame.payload))
        except Exception:
            sigs = []
        # Recreate detail rows under the parent (flat insertion right after parent index)
        # First remove old
        for child_iid in list(children_map.values()):
            try:
                self.tree.delete(child_iid)
            except Exception:
                pass
        children_map.clear()
        # Insert new in order
        try:
            base_index = self.tree.index(parent_iid)
        except Exception:
            base_index = None
        insert_index = (base_index + 1) if base_index is not None else 'end'
        for (name, val) in sigs:
            label = f"  {name}={val}" if val != '' else f"  {name}"
            try:
                # Build a row with only Decoded column populated (others blank)
                blank = ('', '', '', '', '', '')
                row_values = (*blank, label)
                child_iid = self.tree.insert('', insert_index, values=row_values, tags=('detail',))
                children_map[name] = child_iid
                # Map child row back to its signal and parent for plotting
                try:
                    self._signal_by_child_iid[child_iid] = (parent_iid, frame.proto, frame.can_id)
                except Exception:
                    self._signal_by_child_iid = {child_iid: (parent_iid, frame.proto, frame.can_id)}
                if isinstance(insert_index, int):
                    insert_index += 1
            except Exception:
                pass

    def _decoded_text(self, frame: BusFrame) -> str:
        """Compose Decoded column text by combining built-in heuristics and LDF info."""
        # Start with existing generic decode (e.g., XCP demo)
        base = ''
        try:
            base = decode(frame)
        except Exception:
            base = ''
        if frame.proto == 'CAN':
            parts = []
            try:
                fname = self.dbc_frames_by_id.get(frame.can_id)
                if fname:
                    parts.append(f"Frame={fname}")
            except Exception:
                pass
            try:
                if callable(self._dbc_advanced_decoder):
                    adv = self._dbc_advanced_decoder(frame.can_id, bytes(frame.payload))
                    if adv and adv != (parts[0] if parts else ''):
                        parts.append(adv)
            except Exception:
                pass
            if base and parts:
                return base + " | " + " | ".join(parts)
            if parts:
                return " | ".join(parts)
            return base
        if frame.proto != 'LIN':
            return base
        # LDF-based annotations
        parts = []
        # Frame name from basic LDF map
        try:
            fname = self.ldf_frames_by_id.get(frame.can_id)
            if fname:
                parts.append(f"Frame={fname}")
        except Exception:
            pass
        # Basic signals summary (count) if available and no advanced
        try:
            basics = getattr(self, '_ldf_basic_signals_by_id', None)
            if basics and not callable(self._ldf_advanced_decoder):
                specs = basics.get(frame.can_id) or []
                if specs:
                    parts.append(f"Signals={len(specs)}")
        except Exception:
            pass
        # Advanced decode summary if available (use frame name already present)
        try:
            if callable(self._ldf_advanced_decoder):
                adv = self._ldf_advanced_decoder(frame.can_id, bytes(frame.payload))
                if adv and adv != (parts[0] if parts else ''):
                    parts.append(adv)
        except Exception:
            pass
        # Merge
        if base and parts:
            return base + " | " + " | ".join(parts)
        if parts:
            return " | ".join(parts)
        return base

    def _extract_bits_le(self, payload: bytes, start_bit: int, length: int) -> int:
        """Extract little-endian bitfield value from payload bytes.

        start_bit: 0-based bit index where 0 is LSB of byte0.
        length: number of bits.
        """
        if length <= 0:
            return 0
        # Build a bit list LSB-first across bytes
        bits: list[int] = []
        for b in payload:
            for i in range(8):
                bits.append((b >> i) & 1)
        end = start_bit + length
        if end > len(bits):
            # zero-extend if needed
            bits.extend([0] * (end - len(bits)))
        val = 0
        for i in range(length):
            if bits[start_bit + i]:
                val |= (1 << i)
        return val

    def _format_signal_value(self, signal_name: str, raw_value) -> str:
        """Format a signal value using LDF Signal_representation if available.

        - If a logical_value mapping exists, use its label.
        - Else if a physical_value tuple exists, apply scale/offset and append name.
        - Else return the raw value as string.
        """
        try:
            # Unknown or empty
            if raw_value is None:
                return ''
            if isinstance(raw_value, str):
                # Already a human string (from advanced decoder perhaps)
                # But prefer mapping if it exists and raw_value is numeric-as-string
                try:
                    n = int(raw_value)
                    raw_value = n
                except Exception:
                    return raw_value
            # Get representation type for this signal
            info = self._ldf_get_representation_info(signal_name)
            if not isinstance(info, dict) or not info:
                return str(raw_value)
            # Logical mapping first
            logical = info.get('logical') if isinstance(info, dict) else None
            if isinstance(logical, dict):
                try:
                    key = int(raw_value)
                    if key in logical:
                        return str(logical[key])
                except Exception:
                    pass
            # Physical mapping
            phys = info.get('physical') if isinstance(info, dict) else None
            if isinstance(phys, dict):
                try:
                    val = float(raw_value)
                    scale = float(phys.get('scale', 1.0))
                    offset = float(phys.get('offset', 0.0))
                    name = str(phys.get('name') or '').strip()
                    phys_val = val * scale + offset
                    # Choose a clean representation
                    if abs(phys_val - round(phys_val)) < 1e-6:
                        s = f"{int(round(phys_val))}"
                    else:
                        s = f"{phys_val:.3f}".rstrip('0').rstrip('.')
                    return f"{s} {name}".rstrip() if name else s
                except Exception:
                    pass
            # Fallback to raw
            return str(raw_value)
        except Exception:
            return str(raw_value)

    def _on_tree_click(self, event) -> None:
        """Toggle expand/collapse when clicking the Decoded column."""
        try:
            iid = self.tree.identify_row(event.y)
            if not iid:
                return
            col = self.tree.identify_column(event.x)
            cols = list(self.tree['columns'])
            try:
                idx = cols.index('decoded') + 1
            except ValueError:
                return
            if col != f'#{idx}':
                return
            # Toggle expansion state
            if iid in self._expanded_rows:
                self._expanded_rows.remove(iid)
            else:
                self._expanded_rows.add(iid)
            # Update Decoded prefix visually by flipping [+]/[-]
            try:
                cur = self.tree.item(iid, 'values')
                if cur and len(cur) >= idx:
                    dec = cur[idx-1]
                    if isinstance(dec, str):
                        if dec.strip().startswith('[-]'):
                            new_dec = '[+] ' + dec.strip()[3:].lstrip()
                        elif dec.strip().startswith('[+]'):
                            new_dec = '[-] ' + dec.strip()[3:].lstrip()
                        else:
                            new_dec = ('[-] ' if iid in self._expanded_rows else '[+] ') + dec
                        new_vals = list(cur)
                        new_vals[idx-1] = new_dec
                        self.tree.item(iid, values=tuple(new_vals))
            except Exception:
                pass
            # (Re)build detail rows for the corresponding protocol
            try:
                key = self.row_key_by_iid.get(iid)
                if key:
                    proto, pid = key
                    payload = self._last_rx_payload_by_key.get((proto, pid), b'')
                    frame = BusFrame(proto=proto, can_id=pid, payload=payload, src_addr='local', direction='RX')
                    self._update_decoded_children(iid, frame)
            except Exception:
                pass
        except Exception:
            pass

    def _clear_decoded_details(self) -> None:
        """Collapse all rows, remove inserted signal detail rows, and reset Decoded prefixes."""
        # Remove all detail child rows
        try:
            for parent_iid, cmap in list(getattr(self, '_signal_rows_by_parent', {}).items()):
                for child_iid in list(cmap.values()):
                    try:
                        self.tree.delete(child_iid)
                    except Exception:
                        pass
                self._signal_rows_by_parent[parent_iid] = {}
        except Exception:
            pass
        # Clear expansion state
        try:
            self._expanded_rows.clear()
        except Exception:
            self._expanded_rows = set()
        # Clear child->signal mapping
        try:
            self._signal_by_child_iid.clear()
        except Exception:
            self._signal_by_child_iid = {}
        # Reset Decoded column prefix to [+] for all remaining parent rows
        try:
            cols = list(self.tree['columns'])
            idx = cols.index('decoded') if 'decoded' in cols else -1
            if idx >= 0:
                idx += 1  # Treeview columns are 1-based in identify
                for iid in self.tree.get_children(''):
                    try:
                        vals = list(self.tree.item(iid, 'values'))
                        if not vals or len(vals) < idx:
                            continue
                        dec = vals[idx-1]
                        if isinstance(dec, str):
                            s = dec.strip()
                            if s.startswith('[-]'):
                                vals[idx-1] = '[+] ' + s[3:].lstrip()
                            elif s.startswith('[+]'):
                                # ensure spacing normalized
                                vals[idx-1] = '[+] ' + s[3:].lstrip()
                            else:
                                vals[idx-1] = '[+] ' + s
                            self.tree.item(iid, values=tuple(vals))
                    except Exception:
                        pass
        except Exception:
            pass

    def _on_plot_button(self) -> None:
        # Ensure matplotlib is available
        if not _MPL_OK:
            messagebox.showinfo('Graph', 'Matplotlib is not installed. Install with:\n\npython -m pip install matplotlib')
            return
        # If a specific signal row is selected, plot that single signal.
        try:
            sels = self.tree.selection()
            if sels:
                iid = sels[0]
                info = self._signal_by_child_iid.get(iid)
                if info:
                    _parent_iid, proto, can_id = info
                    # Extract signal name from the child row's Decoded label
                    try:
                        vals = self.tree.item(iid, 'values')
                        label = vals[-1] if vals else ''
                        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", str(label).strip())
                        sig_name = m.group(1) if m else None
                    except Exception:
                        sig_name = None
                    if sig_name:
                        self._open_plot_window(proto, int(can_id), sig_name)
                        return
        except Exception:
            pass
        # Otherwise, open a selection dialog to choose signals to plot (supports LIN LDF and CAN DBC).
        has_ldf = bool(getattr(self, 'ldf_path', None) and getattr(self, '_ldf_basic_signals_by_id', None))
        has_dbc = bool(getattr(self, 'dbc_path', None) and (getattr(self, '_dbc_id_to_message', None) or getattr(self, '_dbc_basic_signals_by_id', None)))
        if has_ldf or has_dbc:
            self._open_signal_select_dialog()
            return
        # Fallback info if nothing applicable
        messagebox.showinfo('Graph', 'No signal selected and no database loaded. Load an LDF/DBC or select a decoded signal row.')

    def _open_plot_window(self, proto: str, can_id: int, sig_name: str) -> None:
        key = (proto, can_id, sig_name)
        if key in self._plot_windows:
            try:
                win = self._plot_windows[key]['win']
                win.lift()
                return
            except Exception:
                pass
        # Create plot window
        win = tk.Toplevel(self.root)
        win.title(f"Graph: {proto} 0x{can_id:03X} {sig_name}")
        # Controls row for Y axis editing (step removed; only min/max + labels)
        ctrl = ttk.Frame(win)
        ctrl.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(ctrl, text='Y min').pack(side=tk.LEFT)
        ymin_var = tk.StringVar(value='')
        ttk.Entry(ctrl, width=8, textvariable=ymin_var).pack(side=tk.LEFT, padx=(4,8))
        ttk.Label(ctrl, text='Y max').pack(side=tk.LEFT)
        ymax_var = tk.StringVar(value='')
        ttk.Entry(ctrl, width=8, textvariable=ymax_var).pack(side=tk.LEFT, padx=(4,8))
        fig = Figure(figsize=(6, 3), dpi=100, constrained_layout=True)
        ax = fig.add_subplot(111)
        ax.set_xlabel('Time (s)')
        # Reduce y-label font size to very small and center align
        ax.set_ylabel(sig_name, fontsize=4, horizontalalignment='center')
        # Apply consistent, compact styling
        try:
            self._style_axes_pretty(ax)
        except Exception:
            pass
        line, = ax.plot([], [], '-', lw=1.4, alpha=0.95)
        canvas = FigureCanvasTkAgg(fig, master=win)
        canvas_widget = canvas.get_tk_widget()
        canvas_widget.pack(fill=tk.BOTH, expand=True)
        state = {'win': win, 'fig': fig, 'ax': ax, 'line': line, 'canvas': canvas}
        self._plot_windows[key] = state

        # Default integer locator; then override from DB below
        try:
            ax.yaxis.set_major_locator(MultipleLocator(1))
        except Exception:
            pass

        # Configure Y axis from database (LDF/DBC)
        try:
            self._apply_ldf_y_axis(ax, proto, can_id, sig_name)
        except Exception:
            pass

        # Add status annotation (e.g., for 0/1 logical state)
        try:
            ann = ax.text(0.01, 0.95, '', transform=ax.transAxes, fontsize=8, color='#444',
                          va='top', ha='left')
        except Exception:
            ann = None

        def _tick():
            try:
                hist = self._signal_history.get(key, [])
                if hist:
                    t0 = hist[0][0]
                    xs = [t - t0 for (t, _v) in hist]
                    ys = [v for (_t, v) in hist]
                    line.set_data(xs, ys)
                    # Update annotation for 0/1 with label
                    try:
                        if ann is not None and ys:
                            v = ys[-1]
                            iv = int(round(v))
                            if abs(v - iv) < 1e-6:
                                lbl = self._lookup_signal_label(proto, can_id, sig_name, iv)
                                if lbl and (iv in (0, 1)):
                                    ann.set_text(f"{sig_name}: {lbl}")
                                else:
                                    ann.set_text('')
                    except Exception:
                        pass
                    ax.relim()
                    try:
                        ax.autoscale_view(scalex=True, scaley=False)
                    except Exception:
                        ax.autoscale_view()
                    canvas.draw_idle()
            except Exception:
                pass
            try:
                if win.winfo_exists():
                    win.after(500, _tick)
            except Exception:
                pass

        def apply_y_settings():
            # Apply min/max; for LIN logical signals keep discrete filtered ticks
            use_discrete = False
            ticks = []
            labels = []
            # Determine if this is a LIN logical signal and build filtered ticks
            try:
                if proto == 'LIN':
                    rep_types = getattr(self, '_ldf_representation_types', {}) or {}
                    sig_to_type = getattr(self, '_ldf_signal_to_type', {}) or {}
                    tname = sig_to_type.get(sig_name)
                    info = rep_types.get(tname) or {}
                    logical = info.get('logical') if isinstance(info, dict) else None
                    if isinstance(logical, dict) and logical:
                        filt = [(int(k), str(v)) for k, v in logical.items() if not re.search(r"\binvalid\b", str(v), re.IGNORECASE)]
                        if filt:
                            use_discrete = True
                            pairs = sorted(filt, key=lambda kv: kv[0])
                            ticks = [k for (k, _v) in pairs]
                            labels = [f"{k}({v})" for (k, v) in pairs]
            except Exception:
                pass
            try:
                if use_discrete and ticks:
                    ax.set_yticks(ticks)
                    ax.set_yticklabels(labels)
            except Exception:
                pass
            try:
                ymin_s = ymin_var.get().strip(); ymax_s = ymax_var.get().strip()
                if ymin_s != '' and ymax_s != '':
                    ymin_v = float(ymin_s); ymax_v = float(ymax_s)
                    if ymax_v <= ymin_v:
                        ymax_v = ymin_v + 1.0
                    ax.set_ylim(ymin_v, ymax_v)
                elif use_discrete and ticks:
                    # If limits not provided, keep tight around discrete ticks with margin
                    try:
                        ymin_v = float(min(ticks)); ymax_v = float(max(ticks))
                        if ymax_v <= ymin_v: ymax_v = ymin_v + 1.0
                        margin = 0.2 * max(1.0, (ymax_v - ymin_v))
                        ax.set_ylim(ymin_v - margin, ymax_v + margin)
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                canvas.draw_idle()
            except Exception:
                pass

        # Prepare mapping for Labels dialog
        mapping = self._get_signal_mapping(proto, can_id, sig_name)

        def show_labels():
            if not mapping:
                messagebox.showinfo('Labels', 'No label mapping defined for this signal.')
                return
            lw = tk.Toplevel(win)
            lw.title(f"Labels: {sig_name}")
            frm = ttk.Frame(lw, padding=8)
            frm.pack(fill=tk.BOTH, expand=True)
            lb = tk.Listbox(frm, width=40, height=min(20, max(4, len(mapping))))
            lb.pack(fill=tk.BOTH, expand=True)
            for k in sorted(mapping.keys()):
                lb.insert(tk.END, f"{k} : {mapping[k]}")

        ttk.Button(ctrl, text='Apply', command=apply_y_settings).pack(side=tk.LEFT)
        lbl_btn = ttk.Button(ctrl, text='Labels…', command=show_labels)
        lbl_btn.pack(side=tk.LEFT, padx=(6,0))
        # Disable Labels when no mapping exists to avoid confusing dialogs
        try:
            if not mapping:
                lbl_btn.configure(state='disabled')
        except Exception:
            pass

        # Wheel interactions removed per request

        _tick()

    def _open_ldf_all_signals_plot(self) -> None:
        # Ensure there are LDF signals to show
        basics = getattr(self, '_ldf_basic_signals_by_id', {}) or {}
        all_specs = []
        for fid, specs in basics.items():
            for (sname, _start, _len) in specs:
                all_specs.append((fid, sname))
        if not all_specs:
            messagebox.showinfo('Graph', 'LDF is loaded but contains no basic signal placements to graph.')
            return
        key = ('LIN', -1, 'ALL_LDF')
        if key in self._plot_windows:
            try:
                win = self._plot_windows[key]['win']
                win.lift()
                return
            except Exception:
                pass
        # Create multi-line plot window
        win = tk.Toplevel(self.root)
        try:
            title_name = os.path.basename(self.ldf_path) if self.ldf_path else 'LDF'
        except Exception:
            title_name = 'LDF'
        win.title(f"Graph: LIN - All Signals ({title_name})")
        fig = Figure(figsize=(7.5, 4.0), dpi=100, constrained_layout=True)
        ax = fig.add_subplot(111)
        ax.set_xlabel('Time (s)')
        # Reduce y-label font size to very small and center align
        ax.set_ylabel('Value', fontsize=4, horizontalalignment='center')
        try:
            self._style_axes_pretty(ax)
        except Exception:
            pass
        # Create a line for every (id, signal)
        lines: dict[tuple[str,int,str], any] = {}
        for (fid, sname) in all_specs:
            series_key = ('LIN', int(fid), str(sname))
            label = f"0x{int(fid):02X}:{str(sname)}"
            try:
                ln, = ax.plot([], [], '-', lw=1.0, label=label)
            except Exception:
                ln, = ax.plot([], [], '-', lw=1.0)
            lines[series_key] = ln
        # Add legend (may be large; use small font and multiple columns)
        try:
            ax.legend(loc='upper right', fontsize=8, ncol=2, frameon=True, framealpha=0.85, fancybox=True, borderpad=0.4)
        except Exception:
            pass
        canvas = FigureCanvasTkAgg(fig, master=win)
        canvas_widget = canvas.get_tk_widget()
        canvas_widget.pack(fill=tk.BOTH, expand=True)
        state = {'win': win, 'fig': fig, 'ax': ax, 'canvas': canvas, 'lines': lines}
        self._plot_windows[key] = state

        def _tick():
            try:
                # Establish a common t0 across all non-empty series for a shared x-axis
                t0 = None
                for sk in lines.keys():
                    h = self._signal_history.get(sk, [])
                    if h:
                        if t0 is None or h[0][0] < t0:
                            t0 = h[0][0]
                for sk, ln in lines.items():
                    hist = self._signal_history.get(sk, [])
                    if hist and t0 is not None:
                        xs = [t - t0 for (t, _v) in hist]
                        ys = [v for (_t, v) in hist]
                    else:
                        xs, ys = [], []
                    try:
                        ln.set_data(xs, ys)
                    except Exception:
                        pass
                ax.relim()
                ax.autoscale_view()
                canvas.draw_idle()
            except Exception:
                pass
            try:
                if win.winfo_exists():
                    win.after(700, _tick)
            except Exception:
                pass

        _tick()

    def _collect_defined_signals(self) -> list[tuple[str, int, str, str]]:
        """Collect defined signals from loaded LDF (LIN) and DBC (CAN).

        Returns a list of tuples: (proto, id, signal_name, unit_label)
        """
        items: list[tuple[str, int, str, str]] = []
        # LIN from LDF basics
        try:
            basics = getattr(self, '_ldf_basic_signals_by_id', {}) or {}
            rep_types = getattr(self, '_ldf_representation_types', {}) or {}
            sig_to_type = getattr(self, '_ldf_signal_to_type', {}) or {}
            for fid, specs in basics.items():
                for (sname, _start, _len) in specs:
                    unit = ''
                    try:
                        tname = sig_to_type.get(sname)
                        phys = (rep_types.get(tname) or {}).get('physical') if tname else None
                        if isinstance(phys, dict):
                            unit = str(phys.get('name') or '')
                    except Exception:
                        pass
                    items.append(('LIN', int(fid), str(sname), unit))
        except Exception:
            pass
        # CAN from DBC (prefer advanced map, fallback to basic)
        try:
            id_to_msg = getattr(self, '_dbc_id_to_message', None)
            if id_to_msg:
                for cid, msg in list(id_to_msg.items()):
                    try:
                        for s in getattr(msg, 'signals', []) or []:
                            sname = str(getattr(s, 'name', 'SIG'))
                            unit = str(getattr(s, 'unit', '') or '')
                            items.append(('CAN', int(cid), sname, unit))
                    except Exception:
                        continue
            else:
                basics_c = getattr(self, '_dbc_basic_signals_by_id', {}) or {}
                for cid, specs in basics_c.items():
                    for s in specs:
                        try:
                            sname = str(s.get('name', 'SIG'))
                            unit = str(s.get('unit', '') or '')
                            items.append(('CAN', int(cid), sname, unit))
                        except Exception:
                            continue
        except Exception:
            pass
        # Sort: proto, id, name
        try:
            items.sort(key=lambda t: (t[0], t[1], t[2]))
        except Exception:
            pass
        return items

    def _open_signal_select_dialog(self) -> None:
        items = self._collect_defined_signals()
        if not items:
            messagebox.showinfo('Graph', 'No signals found. Load an LDF/DBC or expand a decoded row to view signals.')
            return
        win = tk.Toplevel(self.root)
        win.title('Select signals to graph')
        frm = ttk.Frame(win, padding=8)
        frm.pack(fill=tk.BOTH, expand=True)
        top_row = ttk.Frame(frm)
        top_row.pack(fill=tk.X)
        ttk.Label(top_row, text='Select one or more signals (Ctrl/Shift for multi-select):').pack(side=tk.LEFT, anchor='w')
        # Columns chooser (n-column grid)
        cols_row = ttk.Frame(frm)
        cols_row.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(cols_row, text='Columns').pack(side=tk.LEFT)
        # Default to 1 column (stacked) to match typical CANoe-like layout
        col_var = tk.IntVar(value=1)
        try:
            col_spin = tk.Spinbox(cols_row, from_=1, to=6, width=4, textvariable=col_var)
        except Exception:
            # Fallback: simple Entry if Spinbox unavailable
            col_spin = ttk.Entry(cols_row, width=4, textvariable=col_var)
        col_spin.pack(side=tk.LEFT, padx=(6, 0))
        lb = tk.Listbox(frm, selectmode=tk.EXTENDED, width=60, height=min(20, max(6, len(items))))
        lb.pack(fill=tk.BOTH, expand=True, pady=6)
        # Map listbox index -> (proto,id,name,unit)
        display_map: list[tuple[str,int,str,str]] = []
        for (proto, cid, name, unit) in items:
            # Fix LIN hex width 2, CAN width 3 for consistent formatting
            if proto == 'CAN':
                id_str = f"0x{cid:03X}"
            else:
                id_str = f"0x{cid:02X}"
            text = f"{proto} {id_str} : {name}"
            if unit:
                text += f" [{unit}]"
            lb.insert(tk.END, text)
            display_map.append((proto, cid, name, unit))
        btns = ttk.Frame(frm)
        btns.pack(fill=tk.X, pady=(6,0))
        def on_plot_selected():
            sel = list(lb.curselection())
            if not sel:
                messagebox.showinfo('Graph', 'No signals selected.')
                return
            # Limit max subplots to avoid overly tall windows
            MAX_N = 12
            if len(sel) > MAX_N:
                messagebox.showinfo('Graph', f'Too many signals selected (>{MAX_N}). Showing first {MAX_N}.')
                sel = sel[:MAX_N]
            chosen = [display_map[i] for i in sel]
            try:
                ncols = int(col_var.get())
            except Exception:
                ncols = 2
            ncols = max(1, min(6, ncols))
            win.destroy()
            self._open_multi_signal_plot(chosen, ncols)
        def on_select_all():
            lb.select_set(0, tk.END)
        def on_cancel():
            win.destroy()
        ttk.Button(btns, text='Graph Selected', command=on_plot_selected).pack(side=tk.LEFT)
        ttk.Button(btns, text='Select All', command=on_select_all).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text='Cancel', command=on_cancel).pack(side=tk.RIGHT)

    def _open_multi_signal_plot(self, series_list: list[tuple[str,int,str,str]], ncols: int = 2) -> None:
        if not series_list:
            return
        # Create subplots in an n-column grid with shared X axis (time)
        n = len(series_list)
        ncols = max(1, int(ncols))
        nrows = (n + ncols - 1) // ncols
        # Figure height scales with number of rows
        fig_h = max(3.0, min(2.1 * nrows, 18.0))
        win = tk.Toplevel(self.root)
        win.title('Graph: Selected Signals')
        # Controls row (time window and toolbar placeholder)
        ctrl = ttk.Frame(win)
        ctrl.pack(side=tk.TOP, fill=tk.X)
        fig = Figure(figsize=(max(7.5, 3.5 * min(ncols, n)), fig_h), dpi=100, constrained_layout=True)
        axes: list[any] = []
        for i in range(n):
            row = i // ncols
            col = i % ncols
            share = axes[0] if axes else None
            ax = fig.add_subplot(nrows, ncols, i + 1, sharex=share)
            axes.append(ax)
        lines: list[tuple[tuple[str,int,str], any, any, any]] = []  # (series_key, line, ax, ann)
        # Auto-scale y-label font size based on number of subplots
        n_subplots = len(series_list)
        # Font size decreases as n_subplots increases, min 6, max 11
        base_font = 11
        min_font = 4
        font_size = max(min_font, base_font - int(0.5 * (n_subplots - 1)))
        for i, (proto, cid, name, unit) in enumerate(series_list):
            ax = axes[i]
            ax.set_ylabel(f"{name}{f' [{unit}]' if unit else ''}", fontsize=font_size, horizontalalignment='center')
            # Set x label only for bottom row and hide upper x tick labels
            is_bottom = ((i // ncols) == (nrows - 1))
            if is_bottom:
                ax.set_xlabel('Time (s)')
            try:
                ax.tick_params(labelbottom=is_bottom)
            except Exception:
                pass
            try:
                title_id = f"0x{cid:03X}" if proto == 'CAN' else f"0x{cid:02X}"
                ax.set_title(f"{proto} {title_id}", fontsize=9)
            except Exception:
                pass
            # Consistent compact styling
            try:
                self._style_axes_pretty(ax)
            except Exception:
                pass
            # Default: integer step ticks (will be overridden by DB mapping)
            try:
                ax.yaxis.set_major_locator(MultipleLocator(1))
            except Exception:
                pass
            # Configure Y axis using shared helper
            try:
                self._apply_ldf_y_axis(ax, proto, cid, name)
            except Exception:
                pass
            ln, = ax.plot([], [], '-', lw=1.4, alpha=0.95)
            try:
                ann = ax.text(0.01, 0.95, '', transform=ax.transAxes, fontsize=8, color='#444', va='top', ha='left')
            except Exception:
                ann = None
            lines.append(((proto, cid, name), ln, ax, ann))
        # constrained_layout=True on Figure handles layout; avoid tight_layout()
        canvas = FigureCanvasTkAgg(fig, master=win)
        canvas_widget = canvas.get_tk_widget()
        canvas_widget.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        # Toolbar for interactive pan/zoom
        try:
            toolbar = NavigationToolbar2Tk(canvas, ctrl)
            toolbar.update()
        except Exception:
            toolbar = None
        # (Per-graph Y controls will be created below the canvas)
        # Right: Time window controls (seconds)
        tw_row = ttk.Frame(ctrl)
        tw_row.pack(side=tk.RIGHT)
        ttk.Label(tw_row, text='Window (s)').pack(side=tk.LEFT)
        win_var = tk.DoubleVar(value=30.0)
        try:
            win_entry = ttk.Entry(tw_row, width=8, textvariable=win_var)
        except Exception:
            win_entry = tk.Entry(tw_row, width=8, textvariable=win_var)
        win_entry.pack(side=tk.LEFT, padx=(4,0))
        state_window = {'x_window_sec': 30.0}
        def apply_window(v=None):
            try:
                val = float(win_var.get())
            except Exception:
                val = 30.0
            state_window['x_window_sec'] = max(0.0, val)
        def zoom_in():
            try:
                cur = float(win_var.get())
            except Exception:
                cur = 30.0
            win_var.set(max(0.5, cur/2.0))
            apply_window()
        def zoom_out():
            try:
                cur = float(win_var.get())
            except Exception:
                cur = 30.0
            win_var.set(min(1e6, cur*2.0))
            apply_window()
        def reset_auto():
            win_var.set(0.0)
            apply_window()
        ttk.Button(tw_row, text='Apply', command=apply_window).pack(side=tk.LEFT, padx=4)
        ttk.Button(tw_row, text='Zoom In', command=zoom_in).pack(side=tk.LEFT)
        ttk.Button(tw_row, text='Zoom Out', command=zoom_out).pack(side=tk.LEFT, padx=(4,0))
        ttk.Button(tw_row, text='Reset', command=reset_auto).pack(side=tk.LEFT, padx=(4,0))

        # Prepare per-axis mapping-aware formatters and default y settings
        series_mappings: dict[tuple[str,int,str], dict[int,str]] = {}
        for (proto_i, cid_i, name_i, _unit) in series_list:
            try:
                series_mappings[(proto_i, cid_i, name_i)] = self._get_signal_mapping(proto_i, cid_i, name_i)
            except Exception:
                series_mappings[(proto_i, cid_i, name_i)] = {}
        # Map axes to their series key for hover interactions
        ax_to_series: dict[any, tuple[str,int,str]] = {}
        for (sk, ln, ax, ann) in lines:
            ax_to_series[ax] = sk
        # Per-graph bottom Y controls removed as requested

        def _tick():
            try:
                # Common t0 across all non-empty series so x-axes line up
                t0 = None
                for (sk, _ln, _ax, _ann) in lines:
                    h = self._signal_history.get(sk, [])
                    if h:
                        if t0 is None or h[0][0] < t0:
                            t0 = h[0][0]
                for (sk, ln, ax, ann) in lines:
                    hist = self._signal_history.get(sk, [])
                    if hist and t0 is not None:
                        xs = [t - t0 for (t, _v) in hist]
                        ys = [v for (_t, v) in hist]
                    else:
                        xs, ys = [], []
                    try:
                        ln.set_data(xs, ys)
                        # Annotation for 0/1 state with label
                        try:
                            if ann is not None and ys:
                                v = ys[-1]
                                iv = int(round(v))
                                if abs(v - iv) < 1e-6 and (iv in (0, 1)):
                                    proto_i, cid_i, name_i = sk
                                    lbl = self._lookup_signal_label(proto_i, cid_i, name_i, iv)
                                    if lbl:
                                        ann.set_text(f"{name_i}: {lbl}")
                                    else:
                                        ann.set_text('')
                                else:
                                    ann.set_text('')
                        except Exception:
                            pass
                        ax.relim()
                        # Preserve Y tick labels/limits set from LDF by only autoscaling X
                        try:
                            ax.autoscale_view(scalex=True, scaley=False)
                        except Exception:
                            ax.autoscale_view()
                    except Exception:
                        pass
                # Apply time window if set (>0): show last N seconds across shared X
                try:
                    win_sec = float(state_window.get('x_window_sec') or 0.0)
                except Exception:
                    win_sec = 0.0
                if win_sec > 0.0:
                    # Find latest x among all series
                    xmax = 0.0
                    for (sk, _ln, _ax, _ann) in lines:
                        h = self._signal_history.get(sk, [])
                        if h and t0 is not None:
                            xlast = h[-1][0] - t0
                            if xlast > xmax:
                                xmax = xlast
                    xmin = max(0.0, xmax - win_sec)
                    for (_sk, _ln, ax, _ann) in lines:
                        try:
                            ax.set_xlim(xmin, xmax if xmax > xmin else xmin + 1.0)
                        except Exception:
                            pass
                canvas.draw_idle()
            except Exception:
                pass
            try:
                if win.winfo_exists():
                    win.after(600, _tick)
            except Exception:
                pass
        _tick()

    # ----- Backend connect/disconnect -----
    def can_connect(self) -> None:
        global can_connected_backend, can_connected_baud, rx_proc_can_peak
        baud = int(self.can_baud.get() or '500000')
        # PEAK backend only
        script = os.path.abspath(os.path.join(CAN_DIR, 'can_sniffer_peak.py'))
        if not os.path.isfile(script):
            messagebox.showerror('CAN', 'can_sniffer_peak.py not found')
            return
        try:
            rx_proc_can_peak = subprocess.Popen([sys.executable, script, '--baud', str(baud)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(0.6)
            rc = rx_proc_can_peak.poll()
            if rc is not None and rc != 0:
                errout = ''
                try:
                    errout = (rx_proc_can_peak.stderr.read() or '').strip()
                except Exception:
                    errout = ''
                rx_proc_can_peak = None
                message = 'PEAK CAN connect failed' + (f"\n{errout}" if errout else '')
                messagebox.showerror('CAN', message)
                return
        except Exception as e:
            messagebox.showerror('CAN', str(e))
            return
        can_connected_backend = 'peak'
        can_connected_baud = baud
        # Start stderr monitor thread and mark running
        try:
            self.peak_can_running = True
            t = threading.Thread(target=self._monitor_peak_proc, args=('CAN', rx_proc_can_peak), daemon=True)
            t.start()
        except Exception:
            pass
        # Start stdout reader to feed frames
        try:
            self._clear_queue()
            self.time_zero_can = time.time()
            self._start_can_stdout_reader()
        except Exception:
            pass
        # Disable settings while connected
        try:
            self.can_backend_cb.configure(state='disabled')
            self.can_baud_entry.configure(state='disabled')
        except Exception:
            pass
        messagebox.showinfo('CAN', f'Connected backend: PEAK @ {baud} bps')

    def can_disconnect(self) -> None:
        global can_connected_backend, can_connected_baud, rx_proc_can_peak
        # Stop any ongoing CAN TX (process + UI preview) as part of disconnect
        global tx_proc_can
        try:
            if tx_proc_can and tx_proc_can.poll() is None:
                tx_proc_can.terminate()
        except Exception:
            pass
        finally:
            tx_proc_can = None
        try:
            self._stop_tx_preview('CAN')
        except Exception:
            pass
        with active_tx_lock:
            for proto_id in list(active_tx_ids):
                if proto_id[0] == 'CAN':
                    active_tx_ids.discard(proto_id)
        if rx_proc_can_peak and rx_proc_can_peak.poll() is None:
            try:
                rx_proc_can_peak.terminate()
            except Exception:
                pass
        rx_proc_can_peak = None
        can_connected_backend = None
        can_connected_baud = None
        self.peak_can_running = False
        # Stop stdout reader will exit when process ends
        try:
            # Remove CAN rows from the table
            keys_to_del = [k for k in self.row_index.keys() if k[0] == 'CAN']
            for k in keys_to_del:
                iid = self.row_index.pop(k, None)
                if iid:
                    try:
                        self.tree.delete(iid)
                    except Exception:
                        pass
        except Exception:
            pass
        # Reset CAN time baseline
        self.time_zero_can = None
        # Clear any Decoded expansions/details globally
        try:
            self._clear_decoded_details()
        except Exception:
            pass
        # Re-enable settings
        try:
            self.can_backend_cb.configure(state='readonly')
            self.can_baud_entry.configure(state='normal')
        except Exception:
            pass
        if not getattr(self, 'shutting_down', False):
            messagebox.showinfo('CAN', 'Disconnected')

    def lin_connect(self) -> None:
        global lin_connected_backend, lin_connected_baud, rx_proc_lin_peak
        baud = int(self.lin_baud.get() or '19200')
        # PEAK backend only
        script = os.path.abspath(os.path.join(LIN_DIR, 'lin_sniffer_peak.py'))
        if not os.path.isfile(script):
            messagebox.showerror('LIN', 'lin_sniffer_peak.py not found')
            return
        try:
            # On connect, do not start RX sniffer yet. We'll start it when TX starts.
            # Validate LDF-derived filters exist (for later use) but skip launching process now.
            pass
        except Exception as e:
            messagebox.showerror('LIN', str(e))
            return
        lin_connected_backend = 'peak'
        lin_connected_baud = baud
        # Mark as connected but keep RX stopped until TX starts
        self.peak_lin_running = False
        # Disable settings while connected
        try:
            self.lin_backend_cb.configure(state='disabled')
            self.lin_baud_entry.configure(state='disabled')
        except Exception:
            pass
        # Require LDF to enable TX controls while connected
        try:
            self._set_lin_tx_controls_enabled(bool(self.ldf_path))
        except Exception:
            pass
        messagebox.showinfo('LIN', f'Connected backend: PEAK @ {baud} bps\n(RX will start when you press "Start TX")')

    def lin_disconnect(self) -> None:
        global lin_connected_backend, lin_connected_baud, rx_proc_lin_peak, tx_proc_lin
        # Stop RX refresh timer
        try:
            self._stop_rx_refresh()
        except Exception:
            pass
        # Stop any ongoing LIN TX (process + UI preview) as part of disconnect
        try:
            if tx_proc_lin and tx_proc_lin.poll() is None:
                try:
                    if tx_proc_lin.stdin:
                        try:
                            tx_proc_lin.stdin.close()
                        except Exception:
                            pass
                    # give it a moment to exit gracefully
                    for _ in range(10):
                        if tx_proc_lin.poll() is not None:
                            break
                        time.sleep(0.05)
                    if tx_proc_lin.poll() is None:
                        tx_proc_lin.terminate()
                except Exception:
                    try:
                        tx_proc_lin.terminate()
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            tx_proc_lin = None
        try:
            self._stop_tx_preview('LIN')
        except Exception:
            pass
        with active_tx_lock:
            for proto_id in list(active_tx_ids):
                if proto_id[0] == 'LIN':
                    active_tx_ids.discard(proto_id)
        if rx_proc_lin_peak and rx_proc_lin_peak.poll() is None:
            try:
                # Suppress error popup for intentional termination
                self._suppress_peak_lin_error = True
                if rx_proc_lin_peak.stdin:
                    try:
                        rx_proc_lin_peak.stdin.close()
                    except Exception:
                        pass
                for _ in range(10):
                    if rx_proc_lin_peak.poll() is not None:
                        break
                    time.sleep(0.05)
                if rx_proc_lin_peak.poll() is None:
                    rx_proc_lin_peak.terminate()
            except Exception:
                try:
                    rx_proc_lin_peak.terminate()
                except Exception:
                    pass
        rx_proc_lin_peak = None
        lin_connected_backend = None
        lin_connected_baud = None
        self.peak_lin_running = False
        # Stdout reader will exit with process
        try:
            keys_to_del = [k for k in self.row_index.keys() if k[0] == 'LIN']
            for k in keys_to_del:
                iid = self.row_index.pop(k, None)
                if iid:
                    try:
                        self.tree.delete(iid)
                    except Exception:
                        pass
        except Exception:
            pass
        # Reset LIN time baseline
        self.time_zero_lin = None
        # Clear any Decoded expansions/details globally
        try:
            self._clear_decoded_details()
        except Exception:
            pass
        # No LIN polling state used
        # Re-enable settings
        try:
            self.lin_backend_cb.configure(state='readonly')
            self.lin_baud_entry.configure(state='normal')
        except Exception:
            pass
        # Re-enable TX controls after disconnect
        try:
            self._set_lin_tx_controls_enabled(True)
        except Exception:
            pass
        if not getattr(self, 'shutting_down', False):
            messagebox.showinfo('LIN', 'Disconnected')

    # ----- TX orchestration -----
    def can_tx_start(self) -> None:
        global tx_proc_can
        can_id_raw = self.can_id.get().strip() or '0'
        try:
            can_id = int(can_id_raw, 0) & 0x7FF
        except Exception:
            messagebox.showerror('CAN', 'Invalid CAN ID')
            return
        data_hex = self.can_data.get().strip()
        period_ms = self.can_period.get().strip() or '1000'
        backend = (can_connected_backend or self.can_backend.get().strip().lower())
        script = 'can_send_peak.py'
        can_send = os.path.abspath(os.path.join(CAN_DIR, script))
        if not os.path.isfile(can_send):
            messagebox.showerror('CAN', f'{script} not found')
            return
        if backend == 'peak' and can_connected_backend != 'peak':
            messagebox.showerror('CAN', 'PEAK backend not connected')
            return
        if tx_proc_can and tx_proc_can.poll() is None:
            try:
                tx_proc_can.terminate()
            except Exception:
                pass
        # Set time baseline on first CAN Start only
        if self.time_zero_can is None:
            self.time_zero_can = time.time()
        cmd = [sys.executable, can_send, '--can-id', f'0x{can_id:03X}', '--data', data_hex, '--period-ms', str(float(period_ms))]
        if backend == 'peak':
            eff_baud = can_connected_baud if can_connected_baud is not None else int(self.can_baud.get() or '500000')
            cmd += ['--baud', str(eff_baud)]
            if self.can_extended.get():
                cmd += ['--extended']
        try:
            tx_proc_can = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            messagebox.showerror('CAN', str(e))
            return
        with active_tx_lock:
            active_tx_ids.add(('CAN', can_id))
        # Set time baseline only on first CAN Start (do not reset when data changes)
        with active_tx_lock:
            any_can_active = any(proto == 'CAN' for (proto, _cid) in active_tx_ids)
        if self.time_zero_can is None or not any_can_active:
            self.time_zero_can = time.time()
        # Start periodic local TX preview so time keeps updating visually and TX cadence is visible
        try:
            self._start_tx_preview('CAN', can_id, float(period_ms), data_hex)
        except Exception:
            pass
        messagebox.showinfo('CAN', 'TX started')

    def can_tx_stop(self) -> None:
        global tx_proc_can
        if tx_proc_can and tx_proc_can.poll() is None:
            try:
                tx_proc_can.terminate()
            except Exception:
                pass
            tx_proc_can = None
        with active_tx_lock:
            active = set(active_tx_ids)
            for proto_id in active:
                if proto_id[0] == 'CAN':
                    active_tx_ids.discard(proto_id)
        try:
            self._stop_tx_preview('CAN')
        except Exception:
            pass
        messagebox.showinfo('CAN', 'TX stopped')

    def lin_tx_start(self) -> None:
        global tx_proc_lin, rx_proc_lin_peak
        lin_id_raw = self.lin_id.get().strip() or '0'
        try:
            lin_id = int(lin_id_raw, 0) & 0x3F
        except Exception:
            messagebox.showerror('LIN', 'Invalid LIN ID')
            return
        data_hex = self.lin_data.get().strip()
        period_ms = self.lin_period.get().strip() or '1000'
        checksum = self.lin_checksum.get().strip().lower()
        backend = (lin_connected_backend or self.lin_backend.get().strip().lower())
        # No implicit polling. Empty data is invalid for TX.
        is_poll = False
        if backend == 'peak' and lin_connected_backend != 'peak':
            messagebox.showerror('LIN', 'PEAK backend not connected')
            return
        # If connected and no LDF loaded, block TX per policy
        if (backend == 'peak') and (lin_connected_backend == 'peak') and not getattr(self, 'ldf_path', None):
            messagebox.showerror('LIN', 'Load an LDF after connecting to enable LIN TX.')
            return
        # If LDF defines TX-eligible IDs, enforce selection
        try:
            tx_ids = list(getattr(self, '_ldf_tx_ids', []) or [])
            if tx_ids and (lin_id not in tx_ids):
                messagebox.showerror('LIN', 'Selected ID is not published by Master in the loaded LDF.')
                return
        except Exception:
            pass
        # Validate data by DLC from LDF if available
        try:
            exp = (getattr(self, '_ldf_dlc_by_id', {}) or {}).get(lin_id)
            if exp is not None:
                # Convert hex to bytes and ensure exact length
                try:
                    payload = bytes.fromhex(data_hex.replace(' ', '')) if data_hex else b''
                except ValueError:
                    messagebox.showerror('LIN', 'Data must be hex bytes (e.g., "11 22 33").')
                    return
                if len(payload) != int(exp):
                    messagebox.showerror('LIN', f'Data length mismatch. LDF DLC={int(exp)} bytes, got {len(payload)}.')
                    return
        except Exception:
            pass
        # Set time baseline on first LIN Start only
        if self.time_zero_lin is None:
            self.time_zero_lin = time.time()
        # Validate data present for TX
        if data_hex == '' or data_hex.isspace():
            messagebox.showerror('LIN', 'Empty data: LIN TX requires data. For RX, just Connect (no Start needed).')
            return
        # Standard sender (PEAK)
        script = 'lin_send_peak.py'
        lin_send = os.path.abspath(os.path.join(LIN_DIR, script))
        if not os.path.isfile(lin_send):
            messagebox.showerror('LIN', f'{script} not found')
            return
        if tx_proc_lin and tx_proc_lin.poll() is None:
            try:
                if tx_proc_lin.stdin:
                    try:
                        tx_proc_lin.stdin.close()
                    except Exception:
                        pass
                for _ in range(10):
                    if tx_proc_lin.poll() is not None:
                        break
                    time.sleep(0.05)
                if tx_proc_lin.poll() is None:
                    tx_proc_lin.terminate()
            except Exception:
                try:
                    tx_proc_lin.terminate()
                except Exception:
                    pass
        cmd = [sys.executable, lin_send, '--lin-id', f'0x{lin_id:02X}', '--data', data_hex, '--period-ms', str(float(period_ms)), '--checksum', checksum]
        if backend == 'peak':
            eff_baud = lin_connected_baud if lin_connected_baud is not None else int(self.lin_baud.get() or '19200')
            cmd += ['--baud', str(eff_baud)]
        try:
            tx_proc_lin = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
        except Exception as e:
            messagebox.showerror('LIN', str(e))
            return
        with active_tx_lock:
            active_tx_ids.add(('LIN', lin_id))
        # For PEAK backend we rely on real RX (sniffer); do NOT inject UI TX preview to avoid double updates
        if backend != 'peak':
            try:
                self._start_tx_preview('LIN', lin_id, float(period_ms), data_hex)
            except Exception:
                pass
        else:
            # Ensure any previous LIN preview is stopped
            try:
                self._stop_tx_preview('LIN')
            except Exception:
                pass
        # Start or restart RX sniffer aligned to TX period, polling all allowed IDs except current TX ID
        try:
            eff_baud = lin_connected_baud if lin_connected_baud is not None else int(self.lin_baud.get() or '19200')
        except Exception:
            eff_baud = int(self.lin_baud.get() or '19200')
        try:
            allow_ids = []
            try:
                # Always include the active TX ID in the sniffer allow-list so it is displayed even if not in LDF
                global LIN_ALLOWED_IDS
                try:
                    s = set(int(i) & 0x3F for i in (LIN_ALLOWED_IDS or set()))
                except Exception:
                    s = set()
                s.add(int(lin_id) & 0x3F)
                LIN_ALLOWED_IDS = s
                allow_ids = sorted(s)
            except Exception:
                allow_ids = [int(lin_id) & 0x3F]
            # Poll all allowed IDs except the current TX ID to avoid echo duplicates
            poll_ids = [fid for fid in allow_ids if fid != lin_id]
            # launch sniffer with polling
            self._launch_lin_sniffer(eff_baud, poll_ids, float(period_ms), show_connected_msg=False)
        except Exception:
            pass
        # Optional refresh loop no longer needed; live RX from sniffer
        messagebox.showinfo('LIN', 'TX started')

    def _inject_tx_preview(self, proto: str, can_id: int, data_hex: str) -> None:
        try:
            payload = bytes.fromhex(data_hex.replace(' ', '')) if data_hex else b''
        except ValueError:
            payload = b''
        frame = BusFrame(proto=proto, can_id=can_id, payload=payload, src_addr='local', direction='TX')
        self.shared_queue.put(frame)

    def _inject_rx_preview(self, can_id: int, payload: bytes) -> None:
        frame = BusFrame(proto='LIN', can_id=can_id, payload=payload or b'', src_addr='local-refresh', direction='RX')
        self.shared_queue.put(frame)

    def lin_tx_stop(self) -> None:
        global tx_proc_lin
        if tx_proc_lin and tx_proc_lin.poll() is None:
            try:
                tx_proc_lin.terminate()
            except Exception:
                pass
            tx_proc_lin = None
        # No special bridge restart needed; RX monitor stays running
        with active_tx_lock:
            active = set(active_tx_ids)
            for proto_id in active:
                if proto_id[0] == 'LIN':
                    active_tx_ids.discard(proto_id)
        try:
            self._stop_tx_preview('LIN')
        except Exception:
            pass
        # Stop RX sniffer when TX stops (start-on-TX policy)
        try:
            global rx_proc_lin_peak
            if rx_proc_lin_peak and rx_proc_lin_peak.poll() is None:
                try:
                    self._suppress_peak_lin_error = True
                    if rx_proc_lin_peak.stdin:
                        try:
                            rx_proc_lin_peak.stdin.close()
                        except Exception:
                            pass
                    for _ in range(10):
                        if rx_proc_lin_peak.poll() is not None:
                            break
                        time.sleep(0.05)
                    if rx_proc_lin_peak.poll() is None:
                        rx_proc_lin_peak.terminate()
                except Exception:
                    try:
                        rx_proc_lin_peak.terminate()
                    except Exception:
                        pass
            rx_proc_lin_peak = None
            self.peak_lin_running = False
        except Exception:
            pass
        # No additional actions
        messagebox.showinfo('LIN', 'TX stopped')

    def _clear_queue(self) -> None:
        try:
            while True:
                self.shared_queue.get_nowait()
        except queue.Empty:
            pass

    def _start_tx_preview(self, proto: str, can_id: int, period_ms: float, data_hex: str) -> None:
        # Cancel any existing preview for this proto
        self._stop_tx_preview(proto)
        # Store state
        if proto == 'CAN':
            self._tx_can_id = can_id
            self._tx_can_period_ms = max(1.0, float(period_ms))
            self._tx_can_data_hex = data_hex or ''
            # First tick immediately
            self._tx_preview_tick('CAN')
        elif proto == 'LIN':
            self._tx_lin_id = can_id
            self._tx_lin_period_ms = max(1.0, float(period_ms))
            self._tx_lin_data_hex = data_hex or ''
            # First tick immediately
            self._tx_preview_tick('LIN')

    def _stop_tx_preview(self, proto: str) -> None:
        try:
            if proto == 'CAN' and self._tx_can_after is not None:
                self.root.after_cancel(self._tx_can_after)
        except Exception:
            pass
        finally:
            if proto == 'CAN':
                self._tx_can_after = None
                self._tx_can_id = None
                self._tx_can_data_hex = ''
        try:
            if proto == 'LIN' and self._tx_lin_after is not None:
                self.root.after_cancel(self._tx_lin_after)
        except Exception:
            pass
        finally:
            if proto == 'LIN':
                self._tx_lin_after = None
                self._tx_lin_id = None
                self._tx_lin_data_hex = ''

    def _tx_preview_tick(self, proto: str) -> None:
        try:
            if proto == 'CAN' and self._tx_can_id is not None:
                self._inject_tx_preview('CAN', self._tx_can_id, self._tx_can_data_hex)
                # schedule next
                delay = int(max(1.0, self._tx_can_period_ms))
                self._tx_can_after = self.root.after(delay, lambda: self._tx_preview_tick('CAN'))
            elif proto == 'LIN' and self._tx_lin_id is not None:
                self._inject_tx_preview('LIN', self._tx_lin_id, self._tx_lin_data_hex)
                delay = int(max(1.0, self._tx_lin_period_ms))
                self._tx_lin_after = self.root.after(delay, lambda: self._tx_preview_tick('LIN'))
        except Exception:
            pass

    def _start_rx_refresh(self) -> None:
        # Deprecated refresh loop when using UDP/bridge. Keep no-op for PEAK stdout.
        if lin_connected_backend != 'peak':
            self._stop_rx_refresh()
            return
        try:
            period_ms = float(self.lin_period.get() or '1000')
        except Exception:
            period_ms = 1000.0
        self._rx_lin_period_ms = max(10.0, period_ms)
        # Cancel any existing
        self._stop_rx_refresh()
        # First tick immediately
        self._rx_refresh_tick()

    def _stop_rx_refresh(self) -> None:
        try:
            if self._rx_lin_after is not None:
                self.root.after_cancel(self._rx_lin_after)
        except Exception:
            pass
        finally:
            self._rx_lin_after = None

    def _rx_refresh_tick(self) -> None:
        try:
            # No refresh needed for non-PEAK
            if lin_connected_backend != 'peak':
                self._stop_rx_refresh()
                return
            # Refresh allowed IDs or last-seen IDs
            ids = set()
            try:
                ids = set(LIN_ALLOWED_IDS) if LIN_ALLOWED_IDS else set()
            except Exception:
                ids = set()
            if not ids:
                # fallback to whatever we have seen
                ids = set(self._last_rx_payload_by_id.keys())
            for id6 in ids:
                # If this ID is actively transmitting, skip refresh to avoid double updates
                try:
                    if ('LIN', id6) in active_tx_ids:
                        continue
                except Exception:
                    pass
                payload = self._last_rx_payload_by_id.get(id6)
                if payload:
                    self._inject_rx_preview(id6, payload)
        except Exception:
            pass
        finally:
            # schedule next
            delay = int(max(10.0, self._rx_lin_period_ms))
            self._rx_lin_after = self.root.after(delay, self._rx_refresh_tick)

    def on_close(self) -> None:
        # Mark shutdown to suppress message boxes
        self.shutting_down = True
        # Stop UI preview timers
        try:
            self._stop_tx_preview('CAN')
        except Exception:
            pass
        try:
            self._stop_tx_preview('LIN')
        except Exception:
            pass
        # Disconnect backends quietly
        try:
            self.can_disconnect()
        except Exception:
            pass
        try:
            self.lin_disconnect()
        except Exception:
            pass
        # RX sources are subprocesses; handled by disconnect()
        # Stop any TX processes
        global tx_proc_can, tx_proc_lin
        try:
            if tx_proc_can and tx_proc_can.poll() is None:
                tx_proc_can.terminate()
        except Exception:
            pass
        finally:
            tx_proc_can = None
        try:
            if tx_proc_lin and tx_proc_lin.poll() is None:
                tx_proc_lin.terminate()
        except Exception:
            pass
        finally:
            tx_proc_lin = None
        # Destroy window
        self.root.destroy()

    # --- Stdout readers for PEAK sniffers ---
    def _start_can_stdout_reader(self) -> None:
        global _can_reader_thread
        proc = rx_proc_can_peak
        if not proc or proc.stdout is None:
            return
        def _reader():
            try:
                for line in iter(proc.stdout.readline, ''):
                    s = line.strip()
                    if not s:
                        continue
                    # Expected format: CAN 0xID DLC HEXHEX...
                    try:
                        parts = s.split()
                        if len(parts) < 4 or parts[0].upper() != 'CAN':
                            continue
                        can_id = int(parts[1], 0) & 0x7FFFFFFF
                        dlc = int(parts[2])
                        data_hex = ''.join(parts[3:]).replace(' ', '')
                        # support spaced bytes as well
                        if len(parts[3:]) > 1 and ' ' in ' '.join(parts[3:]):
                            data_hex = ''.join([p for p in parts[3:] if p])
                        payload = bytes.fromhex(data_hex) if data_hex else b''
                        if dlc >= 0:
                            payload = payload[:max(0, min(8, dlc))]
                        self.shared_queue.put(BusFrame(proto='CAN', can_id=can_id & 0x7FF, payload=payload, src_addr='PEAK', direction='RX'))
                    except Exception:
                        continue
            except Exception:
                pass
        _can_reader_thread = threading.Thread(target=_reader, name='CanStdoutReader', daemon=True)
        _can_reader_thread.start()

    def _start_lin_stdout_reader(self) -> None:
        global _lin_reader_thread
        proc = rx_proc_lin_peak
        if not proc or proc.stdout is None:
            return
        def _reader():
            try:
                for line in iter(proc.stdout.readline, ''):
                    s = line.strip()
                    if not s:
                        continue
                    # Expected format: LIN 0xID DLC HEX HEX ...
                    try:
                        parts = s.split()
                        if len(parts) < 3 or parts[0].upper() != 'LIN':
                            continue
                        lin_id = int(parts[1], 0) & 0x3F
                        dlc = int(parts[2])
                        data_tokens = parts[3:]
                        # tokens as hex bytes
                        hex_str = ''.join(tok for tok in data_tokens)
                        payload = bytes.fromhex(hex_str) if hex_str else b''
                        # enforce expected DLC if any
                        try:
                            exp = LIN_EXPECTED_DLC.get(lin_id)
                            if isinstance(exp, int):
                                if len(payload) < exp:
                                    # pad with 0xFF as per sniffer policy
                                    payload = payload + (b'\xFF' * (exp - len(payload)))
                                if len(payload) > exp:
                                    payload = payload[:exp]
                        except Exception:
                            pass
                        if dlc >= 0:
                            payload = payload[:max(0, min(8, dlc))]
                        self.shared_queue.put(BusFrame(proto='LIN', can_id=lin_id, payload=payload, src_addr='PEAK', direction='RX'))
                    except Exception:
                        continue
            except Exception:
                pass
        _lin_reader_thread = threading.Thread(target=_reader, name='LinStdoutReader', daemon=True)
        _lin_reader_thread.start()

    def _launch_lin_sniffer(self, baud: int, poll_ids: list[int] | None, poll_period_ms: float | None, show_connected_msg: bool = True) -> None:
        """Start or restart the PEAK LIN sniffer with optional polling.

        - If an existing sniffer is running, terminate it quietly first.
        - Uses LDF-derived allow-ids / expected-dlc when available.
        - Starts monitor and stdout reader.
        """
        global rx_proc_lin_peak, lin_connected_backend, lin_connected_baud
        # Terminate existing
        try:
            if rx_proc_lin_peak and rx_proc_lin_peak.poll() is None:
                self._suppress_peak_lin_error = True
                if rx_proc_lin_peak.stdin:
                    try:
                        rx_proc_lin_peak.stdin.close()
                    except Exception:
                        pass
                for _ in range(10):
                    if rx_proc_lin_peak.poll() is not None:
                        break
                    time.sleep(0.05)
                if rx_proc_lin_peak.poll() is None:
                    rx_proc_lin_peak.terminate()
        except Exception:
            pass
        rx_proc_lin_peak = None
        # Build CLI
        script = os.path.abspath(os.path.join(LIN_DIR, 'lin_sniffer_peak.py'))
        allow_ids = []
        exp_map = {}
        try:
            allow_ids = sorted(set(int(i) & 0x3F for i in LIN_ALLOWED_IDS)) if LIN_ALLOWED_IDS else []
        except Exception:
            allow_ids = []
        try:
            exp_map = dict((int(k) & 0x3F, int(v)) for k, v in (LIN_EXPECTED_DLC or {}).items())
        except Exception:
            exp_map = {}
        args_list = [sys.executable, script, '--baud', str(int(baud)), '--mode', 'master']
        if allow_ids:
            allow_str = ','.join(f'0x{fid:02X}' for fid in allow_ids)
            args_list += ['--allow-ids', allow_str]
        if exp_map:
            exp_str = ','.join(f'0x{fid:02X}:{max(0, min(8, int(exp_map.get(fid, 8))))}' for fid in sorted(exp_map.keys()))
            if exp_str:
                args_list += ['--expected-dlc', exp_str]
        # Poll settings
        if poll_ids:
            poll_ids = sorted(set(int(i) & 0x3F for i in poll_ids))
            if poll_ids:
                args_list += ['--poll-ids', ','.join(f'0x{fid:02X}' for fid in poll_ids)]
                args_list += ['--poll-autolength']
                if poll_period_ms is not None:
                    try:
                        args_list += ['--poll-period-ms', str(max(1.0, float(poll_period_ms)))]
                    except Exception:
                        pass
        # Launch
        rx_proc_lin_peak = subprocess.Popen(args_list, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        # Brief settle
        time.sleep(0.4)
        rc = rx_proc_lin_peak.poll()
        if rc is not None and rc != 0:
            errout = ''
            try:
                errout = (rx_proc_lin_peak.stderr.read() or '').strip()
            except Exception:
                errout = ''
            rx_proc_lin_peak = None
            if show_connected_msg:
                message = 'PEAK LIN connect failed' + (f"\n{errout}" if errout else '')
                messagebox.showerror('LIN', message)
            return
        # Start monitor and reader
        try:
            self.peak_lin_running = True
            t = threading.Thread(target=self._monitor_peak_proc, args=('LIN', rx_proc_lin_peak), daemon=True)
            t.start()
        except Exception:
            pass
        try:
            self._clear_queue()
            self.time_zero_lin = time.time()
            self._start_lin_stdout_reader()
        except Exception:
            pass


def main() -> None:
    root = tk.Tk()
    DesktopGUI(root)
    root.mainloop()


if __name__ == '__main__':
    main()
