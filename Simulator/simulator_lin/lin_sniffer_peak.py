#!/usr/bin/env python3
# pyright: reportMissingImports=false
"""
lin_sniffer_peak.py — Master/Slave PLIN sniffer printing frames to stdout (no UDP)

Implements a PEAK PLIN-API client that can:
- Initialize as master or slave
- Configure frame entries (subscriber/publisher) like the PLIN sample
- Optionally issue master headers for selected IDs (poll) so slaves respond
- Read replies and print them as lines to stdout for the GUI to consume

Stdout line format (one per message):
    LIN 0x<ID6> <DLC> <HEX BYTES>
Example:
    LIN 0x29 8 11 22 33 44 55 66 77 88

Windows-only. Requires PLinApi.dll present at simulator_lin/peaklin_api/native/x64.
"""
import argparse
import os
import platform
import signal
import sys
import time
import threading
from pathlib import Path


# Reasonable defaults (can be overridden by CLI)
DEFAULT_ALLOW_IDS = {0x29}
DEFAULT_EXPECTED_DLC = {0x29: 8}
DEFAULT_POLL_IDS = set()  # by default, don't poll; pure monitor unless specified


# ---------- Helpers ----------

def _ensure_windows_and_prepare_dll_path():
    if platform.system() != 'Windows':
        raise RuntimeError('PLIN-API is Windows-only. Run on Windows with PEAK hardware.')

    base = Path(__file__).resolve().parent
    api_root = base / 'peaklin_api'
    include_dir = api_root / 'include'
    native_dir = api_root / 'native' / 'x64'  # repo keeps x64 only

    sys.path.insert(0, str(include_dir))
    add_dir = getattr(os, 'add_dll_directory', None)
    if add_dir is not None:
        add_dir(str(native_dir))
    else:
        os.environ['PATH'] = str(native_dir) + os.pathsep + os.environ.get('PATH', '')

    return include_dir, native_dir


def _parse_ids_list(s: str):
    """Parse a comma-separated list of IDs (hex like 0x29 or decimal)."""
    ids = set()
    if not s:
        return ids
    for part in s.split(','):
        p = part.strip()
        if not p:
            continue
        try:
            if p.lower().startswith('0x'):
                v = int(p, 16)
            else:
                v = int(p)
            ids.add(v & 0x3F)
        except Exception:
            raise argparse.ArgumentTypeError(f'Invalid ID: {p}')
    return ids


def _parse_id_dlc_map(s: str):
    """Parse mapping like "0x29:8,0x3D:8" into {id: dlc}."""
    m = {}
    if not s:
        return m
    for part in s.split(','):
        p = part.strip()
        if not p:
            continue
        try:
            key, val = p.split(':', 1)
            key = key.strip()
            val = val.strip()
            kid = int(key, 16) if key.lower().startswith('0x') else int(key)
            dlc = int(val)
            if dlc < 0:
                dlc = 0
            if dlc > 8:
                dlc = 8
            m[kid & 0x3F] = dlc
        except Exception:
            raise argparse.ArgumentTypeError(f'Invalid id:dlc pair: {p}')
    return m


def _default_len_for_id(fid6: int) -> int:
    # Per LIN 1.2 in sample: 0x00..0x1F→2, 0x20..0x2F→4, 0x30..0x3F→8
    if 0x00 <= fid6 <= 0x1F:
        return 2
    if 0x20 <= fid6 <= 0x2F:
        return 4
    return 8


def _is_diag_id(fid6: int) -> bool:
    return fid6 in (0x3C, 0x3D)


# ---------- CLI ----------

def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument('--baud', type=int, default=19200, help='LIN baudrate')
    ap.add_argument('--mode', choices=['master', 'slave'], default='master', help='Hardware mode to initialize')
    ap.add_argument('--allow-ids', type=str, default='', help='Comma-separated list of 6-bit IDs to accept (e.g., 0x29,0x3D). Empty uses defaults.')
    ap.add_argument('--expected-dlc', type=str, default='', help='Comma-separated id:dlc pairs (e.g., 0x29:8,0x3D:8)')
    ap.add_argument('--poll-ids', type=str, default='', help='Comma-separated list of IDs to actively poll by issuing master headers. Empty=none.')
    ap.add_argument('--poll-period-ms', type=float, default=100.0, help='Per-ID polling period (milliseconds)')
    ap.add_argument('--poll-autolength', action='store_true', help='Use SUBSCRIBER_AUTOLENGTH for poll frames (else SUBSCRIBER)')
    ap.add_argument('--channel-index', type=int, default=0, help='LIN channel index to use (0-based)')
    # No UDP in this version
    ap.add_argument('--poll-startup-wait-ms', type=int, default=0, help='Optional delay before first poll burst (milliseconds)')
    return ap.parse_args()


# ---------- Main ----------

def main():
    args = parse_args()

    try:
        _ensure_windows_and_prepare_dll_path()
    except Exception as e:
        sys.stderr.write(f'[LIN][PEAK] {e}\n')
        sys.exit(2)

    try:
        from PLinApi import (
            PLinApi,
            HLINCLIENT, HLINHW,
            TLINMsg, TLINRcvMsg, TLINFrameEntry,
            TLIN_MSGTYPE_STANDARD,
            TLIN_ERROR_OK,
            TLIN_HARDWAREMODE_SLAVE,
            TLIN_HARDWAREMODE_MASTER,
            TLIN_DIRECTION_PUBLISHER,
            TLIN_DIRECTION_SUBSCRIBER,
            TLIN_DIRECTION_SUBSCRIBER_AUTOLENGTH,
            TLIN_CHECKSUMTYPE_CLASSIC,
            TLIN_CHECKSUMTYPE_ENHANCED,
            TLIN_CHECKSUMTYPE_AUTO,
            FRAME_FLAG_RESPONSE_ENABLE,
            c_ushort, c_uint64, c_ubyte,
            TLINHardwareStatus,
            TLIN_HARDWAREPARAM_TYPE,
            TLIN_HARDWAREPARAM_DEVICE_NUMBER,
            TLIN_HARDWAREPARAM_CHANNEL_NUMBER,
            TLIN_HARDWAREPARAM_MODE,
            TLIN_HARDWAREPARAM_BAUDRATE,
            c_int
        )
    except Exception as e:
        sys.stderr.write(f'[LIN][PEAK] Failed to import PLIN-API wrapper: {e}\n')
        sys.exit(2)

    api = PLinApi()
    if not api.isLoaded():
        sys.stderr.write('[LIN][PEAK] PLinApi.dll could not be loaded. Ensure the correct native DLL is present.\n')
        sys.exit(2)

    # Resolve ID sets/maps
    allow_ids = _parse_ids_list(args.allow_ids)
    if not allow_ids:
        allow_ids = set(DEFAULT_ALLOW_IDS)
    exp_dlc = _parse_id_dlc_map(args.expected_dlc)
    if not exp_dlc:
        exp_dlc = dict(DEFAULT_EXPECTED_DLC)
    poll_ids = _parse_ids_list(args.poll_ids)
    if not poll_ids:
        poll_ids = set(DEFAULT_POLL_IDS)

    # No UDP socket

    h_client = HLINCLIENT()
    err = api.RegisterClient('lin_sniffer_master', 0, h_client)
    if err != TLIN_ERROR_OK:
        sys.stderr.write(f'[LIN][PEAK] RegisterClient failed: {err}\n')
        sys.exit(3)

    # Track connected hardware across lifecycle for proper disconnect on exit
    connected_hw = []
    stopping = {'flag': False}

    def _cleanup():
        try:
            # Best-effort graceful cleanup: disconnect from hardware before removing client
            try:
                for hh in list(connected_hw):
                    try:
                        api.DisconnectClient(h_client, hh)
                    except Exception:
                        pass
            except Exception:
                pass
            api.RemoveClient(h_client)
        except Exception:
            pass

    def _handle_sig(signum, frame):
        stopping['flag'] = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    # Also stop when stdin closes (GUI will close child's stdin for graceful shutdown)
    try:
        if sys.stdin and not sys.stdin.closed:
            def _stdin_watcher():
                try:
                    sys.stdin.read()
                except Exception:
                    pass
                finally:
                    stopping['flag'] = True
            threading.Thread(target=_stdin_watcher, name='LinSnifferStdinWatcher', daemon=True).start()
    except Exception:
        pass

    try:
        # Enumerate hardware (follow sample: first call with 0-len buffer)
        lwCount = c_ushort(0)
        empty_arr = (HLINHW * 0)()
        err = api.GetAvailableHardware(empty_arr, c_ushort(0), lwCount)
        if lwCount.value == 0:
            # Fallback like sample: assume up to 16
            lwCount = c_ushort(16)

        handles_type = HLINHW * lwCount.value
        handles = handles_type()
        buff_size = c_ushort(lwCount.value * 2)
        err = api.GetAvailableHardware(handles, buff_size, lwCount)
        if err != TLIN_ERROR_OK:
            sys.stderr.write(f'[LIN][PEAK] GetAvailableHardware (handles) failed: {err}\n')
            sys.exit(4)

    # Connect to all channels
        hw_mode = TLIN_HARDWAREMODE_MASTER if args.mode == 'master' else TLIN_HARDWAREMODE_SLAVE

        # Build filter mask
        mask_val = 0
        for fid in allow_ids:
            fid6 = int(fid) & 0x3F
            mask_val |= (1 << fid6)
        rcv_mask = c_uint64(mask_val if mask_val else ((1 << 64) - 1))

        # Log available hardware info
        for i in range(lwCount.value):
            lwHw = handles[i]
            if int(lwHw) == 0:
                continue
            lnHwType = c_int(0)
            lnDevNo = c_int(0)
            lnChannel = c_int(0)
            lnMode = c_int(0)
            lnBaud = c_int(0)
            try:
                api.GetHardwareParam(lwHw, TLIN_HARDWAREPARAM_TYPE, lnHwType, 0)
                api.GetHardwareParam(lwHw, TLIN_HARDWAREPARAM_DEVICE_NUMBER, lnDevNo, 0)
                api.GetHardwareParam(lwHw, TLIN_HARDWAREPARAM_CHANNEL_NUMBER, lnChannel, 0)
                api.GetHardwareParam(lwHw, TLIN_HARDWAREPARAM_MODE, lnMode, 0)
                api.GetHardwareParam(lwHw, TLIN_HARDWAREPARAM_BAUDRATE, lnBaud, 0)
                sys.stderr.write(f"[LIN][PEAK][hw] handle={int(lwHw)} type={lnHwType.value} dev={lnDevNo.value} ch={lnChannel.value} mode={lnMode.value} baud={lnBaud.value}\n")
            except Exception:
                pass

        # Choose a single valid handle to reduce interference
        valid_handles = [h for h in handles if int(h) != 0]
        if not valid_handles:
            sys.stderr.write('[LIN][PEAK] No valid hardware handles found.\n')
            sys.exit(4)
        idx = min(max(0, int(args.channel_index)), len(valid_handles) - 1)
        h_hw = valid_handles[idx]
        for i in [idx]:
            err = api.ConnectClient(h_client, h_hw)
            if err != TLIN_ERROR_OK:
                # Resolve error text for clarity
                try:
                    from ctypes import create_string_buffer
                    buf = create_string_buffer(255)
                    if api.GetErrorText(err, 0x09, buf, 255) == TLIN_ERROR_OK and len(buf.value) != 0:
                        err_txt = bytes.decode(buf.value)
                    else:
                        err_txt = str(err)
                except Exception:
                    err_txt = str(err)
                sys.stderr.write(f'[LIN][PEAK] ConnectClient failed on hw[{i}] handle={int(h_hw)}: {err} ({err_txt})\n')
                continue
            # Initialize hardware only if mode/baud differ to avoid re-initializing other clients
            try:
                curMode = c_int(0)
                curBaud = c_int(0)
                api.GetHardwareParam(h_hw, TLIN_HARDWAREPARAM_MODE, curMode, 0)
                api.GetHardwareParam(h_hw, TLIN_HARDWAREPARAM_BAUDRATE, curBaud, 0)
                need_init = (int(curMode.value) != (0 if hw_mode == TLIN_HARDWAREMODE_SLAVE else 1)) or (int(curBaud.value) != int(args.baud))
            except Exception:
                need_init = True
            if need_init:
                err = api.InitializeHardware(h_client, h_hw, hw_mode, c_ushort(args.baud))
                if err != TLIN_ERROR_OK:
                    try:
                        from ctypes import create_string_buffer
                        buf = create_string_buffer(255)
                        if api.GetErrorText(err, 0x09, buf, 255) == TLIN_ERROR_OK and len(buf.value) != 0:
                            err_txt = bytes.decode(buf.value)
                        else:
                            err_txt = str(err)
                    except Exception:
                        err_txt = str(err)
                    sys.stderr.write(f'[LIN][PEAK] InitializeHardware failed on hw[{i}] handle={int(h_hw)}: {err} ({err_txt})\n')
            # Apply filter
            err = api.SetClientFilter(h_client, h_hw, rcv_mask)
            if err != TLIN_ERROR_OK:
                try:
                    from ctypes import create_string_buffer
                    buf = create_string_buffer(255)
                    if api.GetErrorText(err, 0x09, buf, 255) == TLIN_ERROR_OK and len(buf.value) != 0:
                        err_txt = bytes.decode(buf.value)
                    else:
                        err_txt = str(err)
                except Exception:
                    err_txt = str(err)
                sys.stderr.write(f'[LIN][PEAK] SetClientFilter failed on hw[{i}] handle={int(h_hw)}: {err} ({err_txt})\n')
            connected_hw.append(h_hw)

        if not connected_hw:
            sys.stderr.write('[LIN][PEAK] No hardware channels connected.\n')
            sys.exit(5)

        # Configure frame entries only for poll IDs (subscriber). Avoid touching other IDs to prevent
        # interfering with a running publisher (sender) in another client.
        for h_hw in connected_hw:
            for fid6 in sorted(poll_ids):
                # Direction: subscriber (auto-length optional)
                direction = TLIN_DIRECTION_SUBSCRIBER_AUTOLENGTH if args.poll_autolength else TLIN_DIRECTION_SUBSCRIBER
                # Choose checksum type: diagnostics classic, else ENHANCED (matches sample defaults)
                cst = TLIN_CHECKSUMTYPE_CLASSIC if _is_diag_id(fid6) else TLIN_CHECKSUMTYPE_ENHANCED
                # Determine length
                length = int(exp_dlc.get(fid6, _default_len_for_id(fid6)))
                if length < 0:
                    length = 0
                if length > 8:
                    length = 8
                # Set frame entry
                fe = TLINFrameEntry()
                fe.FrameId = c_ubyte(fid6)
                fe.Length = c_ubyte(length if length > 0 else _default_len_for_id(fid6))
                fe.Direction = direction
                fe.ChecksumType = cst
                fe.Flags = FRAME_FLAG_RESPONSE_ENABLE
                # Initialize data bytes to 0 for clarity
                for k in range(8):
                    fe.InitialData[k] = 0
                err = api.SetFrameEntry(h_client, h_hw, fe)
                if err != TLIN_ERROR_OK:
                    try:
                        hw_print = getattr(h_hw, 'value', h_hw)
                    except Exception:
                        hw_print = h_hw
                    sys.stderr.write(f'[LIN][PEAK] SetFrameEntry ID=0x{fid6:02X} failed on hw={hw_print}: {err}\n')

        sys.stderr.write(f"[LIN][PEAK] Sniffer started (mode={args.mode}) allow={sorted([hex(i) for i in allow_ids])} poll={sorted([hex(i) for i in poll_ids])}\n")

        # Optional startup wait
        if args.poll_startup_wait_ms and args.poll_startup_wait_ms > 0:
            time.sleep(args.poll_startup_wait_ms / 1000.0)

        # Prepare polling timeline
        poll_period_s = max(0.001, float(args.poll_period_ms) / 1000.0)
        next_poll_at = {fid6: 0.0 for fid6 in poll_ids}

        rcv = TLINRcvMsg()

        # Helper to robustly extract integer from ctypes/bytes
        def _ival(x):
            try:
                return int(x)
            except Exception:
                pass
            try:
                v = getattr(x, 'value')
                try:
                    return int(v)
                except Exception:
                    pass
                if isinstance(v, (bytes, bytearray)):
                    return v[0] if len(v) else 0
            except Exception:
                pass
            if isinstance(x, (bytes, bytearray)):
                return x[0] if len(x) else 0
            # Fallback (may raise)
            return int(x)
        # Simple runtime stats for diagnostics
        stats = {
            'poll_writes': 0,
            'read_ok': 0,
            'read_nonstd': 0,
            'read_err': 0,
        }
        last_log = time.time()

        def _maybe_poll(now_s: float):
            if args.mode != 'master' or not poll_ids:
                return
            for fid6 in poll_ids:
                due = next_poll_at.get(fid6, 0.0)
                if now_s < due:
                    continue
                # Issue header on each connected hardware
                for h_hw in connected_hw:
                    try:
                        # Build message (header-only)
                        msg = TLINMsg()
                        # Set PID with parity
                        pid = c_ubyte(fid6)
                        api.GetPID(pid)
                        msg.FrameId = pid.value
                        # Length must be 1..8 for LIN_Write. Even with SUBSCRIBER_AUTOLENGTH,
                        # do not send 0: choose expected DLC or a safe default per LIN 1.2.
                        length_used = int(exp_dlc.get(fid6, _default_len_for_id(fid6)))
                        if length_used < 1:
                            length_used = 1
                        if length_used > 8:
                            length_used = 8
                        msg.Length = c_ubyte(length_used)
                        # Direction and checksum type
                        msg.Direction = TLIN_DIRECTION_SUBSCRIBER_AUTOLENGTH if args.poll_autolength else TLIN_DIRECTION_SUBSCRIBER
                        msg.ChecksumType = TLIN_CHECKSUMTYPE_CLASSIC if _is_diag_id(fid6) else TLIN_CHECKSUMTYPE_ENHANCED
                        # Data zeroed (ignored for subscriber header)
                        for k in range(8):
                            msg.Data[k] = 0
                        # Compute checksum (safe even if ignored)
                        api.CalculateChecksum(msg)
                        # Write (header)
                        err_w = api.Write(h_client, h_hw, msg)
                        if err_w != TLIN_ERROR_OK:
                            try:
                                hw_print = getattr(h_hw, 'value', h_hw)
                            except Exception:
                                hw_print = h_hw
                            sys.stderr.write(f'[LIN][PEAK] Write header ID=0x{fid6:02X} on hw={hw_print} failed: {err_w}\n')
                        else:
                            stats['poll_writes'] += 1
                    except Exception as we:
                        sys.stderr.write(f'[LIN][PEAK] Poll error ID=0x{fid6:02X}: {we}\n')
                # schedule next time for this ID
                next_poll_at[fid6] = now_s + poll_period_s

        # Main loop: poll then read
        while not stopping['flag']:
            now = time.time()
            # Opportunistic poll before read
            _maybe_poll(now)

            err = api.Read(h_client, rcv)
            if err == TLIN_ERROR_OK:
                # Compare message type robustly
                if _ival(rcv.Type) == _ival(TLIN_MSGTYPE_STANDARD):
                    try:
                        pid = int(rcv.FrameId) & 0xFF
                        dlc = int(rcv.Length)
                    except Exception:
                        pid, dlc = 0, -1
                    pid6 = pid & 0x3F
                    if pid6 not in allow_ids:
                        continue
                    stats['read_ok'] += 1
                    # DLC normalization
                    exp = exp_dlc.get(pid6)
                    if exp is None:
                        out_len = dlc if 0 <= dlc <= 8 else 0
                    else:
                        out_len = max(0, min(8, int(exp)))
                    # Extract data
                    if 0 <= dlc <= 8:
                        try:
                            raw = bytes(int(b) & 0xFF for b in rcv.Data[:dlc])
                        except Exception:
                            raw = b''
                        if out_len is not None:
                            if len(raw) < out_len:
                                data = raw + (b'\xFF' * (out_len - len(raw)))
                            else:
                                data = raw[:out_len]
                        else:
                            data = raw
                    else:
                        data = b''
                    # Print to stdout for GUI consumption
                    try:
                        hex_bytes = ' '.join(f'{b:02X}' for b in data)
                        print(f'LIN 0x{pid6:02X} {len(data)} {hex_bytes}', flush=True)
                    except Exception:
                        pass
                else:
                    # Non-standard message (status/error); count and trace occasionally
                    stats['read_nonstd'] += 1
                    try:
                        sys.stderr.write(f"[LIN][PEAK][nonstd] type={int(rcv.Type)} errFlags={int(rcv.ErrorFlags)}\n")
                    except Exception:
                        pass
            else:
                stats['read_err'] += 1
                # No message or read error: short sleep to avoid tight spin
                time.sleep(0.001)

            # Periodic diagnostics
            if (now - last_log) >= 1.0:
                try:
                    # Also dump hardware status
                    try:
                        st = TLINHardwareStatus()
                        api.GetStatus(connected_hw[0], st)
                        hw_state = int(st.Status)
                        hw_mode = int(st.Mode)
                    except Exception:
                        hw_state = -1
                        hw_mode = -1
                    sys.stderr.write(
                        f"[LIN][PEAK][trace] pollWrites={stats['poll_writes']} readOk={stats['read_ok']} readNonStd={stats['read_nonstd']} readErr={stats['read_err']} state={hw_state} mode={hw_mode}\n"
                    )
                except Exception:
                    pass
                last_log = now

        sys.stderr.write('[LIN][PEAK] Sniffer stopped by signal.\n')

    finally:
        _cleanup()

    sys.exit(0)


if __name__ == '__main__':
    main()
