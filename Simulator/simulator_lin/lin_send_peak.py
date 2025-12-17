#!/usr/bin/env python3
"""
lin_send_peak.py — LIN sender using PEAK-System hardware (Windows + PLIN-API)

Runs only on Windows where PLinApi.dll is available. Keeps web_gui free of hardware APIs.

Example:
  py -3 lin_send_peak.py --lin-id 0x12 --data "11 22 33" --period-ms 100 --checksum enhanced --baud 19200
"""
import argparse
import os
import platform
import signal
import threading
import sys
import time
from pathlib import Path


def parse_args():
  ap = argparse.ArgumentParser()
  ap.add_argument('--lin-id', required=True, help='LIN ID (0..63) e.g., 0x12 or 18')
  ap.add_argument('--data', default='', help='Hex bytes like "11 22 33" (0..8 bytes)')
  ap.add_argument('--period-ms', type=float, default=1000.0, help='Period in milliseconds between frames')
  ap.add_argument('--checksum', choices=['classic', 'enhanced'], default='enhanced', help='Checksum type')
  ap.add_argument('--baud', type=int, default=19200, help='LIN baudrate')
  ap.add_argument('--device-index', type=int, default=0, help='Index of LIN device to use (when multiple)')
  ap.add_argument('--channel-index', type=int, default=0, help='Channel index to use on device (0 or 1 typically)')
  return ap.parse_args()


def _ensure_windows_and_prepare_dll_path():
  if platform.system() != 'Windows':
    raise RuntimeError('PLIN-API is Windows-only. Run this script on a Windows machine with PEAK hardware.')

  # Add the native DLL folder to the DLL search path based on architecture
  base = Path(__file__).resolve().parent
  api_root = base / 'peaklin_api'
  include_dir = api_root / 'include'
  native_dir = api_root / 'native' / 'x64'  # repo keeps x64 only

  # Make PLinApi.py importable
  sys.path.insert(0, str(include_dir))

  # For Python 3.8+, add_dll_directory is required to load DLLs not on PATH
  add_dir = getattr(os, 'add_dll_directory', None)
  if add_dir is not None:
    add_dir(str(native_dir))
  else:
    os.environ['PATH'] = str(native_dir) + os.pathsep + os.environ.get('PATH', '')

  return include_dir, native_dir


def _parse_hex_bytes(s: str):
  s = s.strip()
  if not s:
    return []
  parts = s.replace(',', ' ').split()
  data = []
  for p in parts:
    v = int(p, 16) if p.lower().startswith('0x') or all(c in '0123456789abcdefABCDEF' for c in p) else int(p)
    if v < 0 or v > 255:
      raise ValueError('Data byte out of range: %r' % p)
    data.append(v)
  if len(data) > 8:
    raise ValueError('LIN data length must be 0..8, got %d' % len(data))
  return data


def main():
  args = parse_args()

  try:
    _ensure_windows_and_prepare_dll_path()
  except Exception as e:
    sys.stderr.write(f'[LIN][PEAK] {e}\n')
    sys.exit(2)

  # Import PLIN-API after DLL path setup
  try:
    from PLinApi import (
      PLinApi,
      HLINCLIENT, HLINHW,
      TLINMsg,
      TLIN_DIRECTION_PUBLISHER,
      TLIN_CHECKSUMTYPE_CLASSIC, TLIN_CHECKSUMTYPE_ENHANCED,
      TLIN_HARDWAREMODE_MASTER,
      TLIN_ERROR_OK,
      c_ubyte, c_ushort, c_int
    )
    from ctypes import byref
  except Exception as e:
    sys.stderr.write(f'[LIN][PEAK] Failed to import PLIN-API wrapper: {e}\n')
    sys.exit(2)

  api = PLinApi()
  if not api.isLoaded():
    sys.stderr.write('[LIN][PEAK] PLinApi.dll could not be loaded. Ensure the correct native DLL is present.\n')
    sys.exit(2)

  # Resolve LIN ID and data
  try:
    lin_id = int(args.lin_id, 0)
    if not (0 <= lin_id <= 63):
      raise ValueError('LIN ID must be 0..63')
    data_bytes = _parse_hex_bytes(args.data)
    length = len(data_bytes)
  except Exception as e:
    sys.stderr.write(f'[LIN][PEAK] Argument error: {e}\n')
    sys.exit(2)

  checksum_type = {'classic': TLIN_CHECKSUMTYPE_CLASSIC, 'enhanced': TLIN_CHECKSUMTYPE_ENHANCED}[args.checksum]

  # Register client
  h_client = HLINCLIENT()
  err = api.RegisterClient('web_gui_lin_sender', 0, h_client)
  if err != TLIN_ERROR_OK:
    sys.stderr.write(f'[LIN][PEAK] RegisterClient failed: {err}\n')
    sys.exit(3)

  # Cleanup handler
  stopping = {'flag': False}
  h_hw_ref = {'val': None}

  def _cleanup():
    try:
      try:
        hh = h_hw_ref.get('val')
      except Exception:
        hh = None
      if hh is not None:
        try:
          api.DisconnectClient(h_client, hh)
        except Exception:
          pass
      api.RemoveClient(h_client)
    except Exception:
      pass

  def _handle_sigint(signum, frame):
    stopping['flag'] = True

  signal.signal(signal.SIGINT, _handle_sigint)
  signal.signal(signal.SIGTERM, _handle_sigint)

  # Stop when stdin closes (GUI will close pipe for graceful shutdown)
  try:
    if sys.stdin and not sys.stdin.closed:
      def _stdin_watcher():
        try:
          sys.stdin.read()
        except Exception:
          pass
        finally:
          stopping['flag'] = True
      threading.Thread(target=_stdin_watcher, name='LinSenderStdinWatcher', daemon=True).start()
  except Exception:
    pass

  try:
    # Enumerate hardware
    count = c_ushort(0)
    dummy = HLINHW()
    err = api.GetAvailableHardware(dummy, c_ushort(0), count)
    if err != TLIN_ERROR_OK or count.value == 0:
      sys.stderr.write('[LIN][PEAK] No LIN hardware found or enumeration failed.\n')
      sys.exit(4)

    # Retrieve handles
    handles_type = HLINHW * count.value
    handles = handles_type()
    buff_size = c_ushort(count.value * 2)  # HLINHW is ushort
    err = api.GetAvailableHardware(handles, buff_size, count)
    if err != TLIN_ERROR_OK:
      sys.stderr.write(f'[LIN][PEAK] GetAvailableHardware (handles) failed: {err}\n')
      sys.exit(4)

    # Choose hardware: flat index (device*2 + channel)
    flat_index = min(args.device_index * 2 + args.channel_index, count.value - 1)
    h_hw = handles[flat_index]
    h_hw_ref['val'] = h_hw

    # Connect client to hardware
    err = api.ConnectClient(h_client, h_hw)
    if err != TLIN_ERROR_OK:
      sys.stderr.write(f'[LIN][PEAK] ConnectClient failed: {err}\n')
      sys.exit(5)

    # Initialize as MASTER at requested baud
    err = api.InitializeHardware(h_client, h_hw, TLIN_HARDWAREMODE_MASTER, c_ushort(args.baud))
    if err != TLIN_ERROR_OK:
      sys.stderr.write(f'[LIN][PEAK] InitializeHardware failed: {err}\n')
      sys.exit(6)

    # Build message
    from PLinApi import TLINMsg  # re-import type for clarity
    msg = TLINMsg()
    # FrameId must include parity bits -> use GetPID on the 6-bit ID
    from PLinApi import c_ubyte as CUB
    pid = CUB(lin_id)
    err = api.GetPID(pid)
    if err != TLIN_ERROR_OK:
      sys.stderr.write(f'[LIN][PEAK] GetPID failed: {err}\n')
      sys.exit(7)
    msg.FrameId = pid.value
    msg.Length = length
    msg.Direction = TLIN_DIRECTION_PUBLISHER
    msg.ChecksumType = checksum_type
    for i, b in enumerate(data_bytes):
      msg.Data[i] = b
    # Let API compute checksum for consistency
    err = api.CalculateChecksum(msg)
    if err != TLIN_ERROR_OK:
      sys.stderr.write(f'[LIN][PEAK] CalculateChecksum failed: {err}\n')
      sys.exit(8)

    period_s = max(0.0, args.period_ms / 1000.0)
    sys.stderr.write(f'[LIN][PEAK] TX started: PID=0x{msg.FrameId:02X} len={length} data={[hex(b) for b in data_bytes]} baud={args.baud} period={period_s}s\n')
    next_t = time.monotonic()
    # Periodic transmit loop
    while not stopping['flag']:
      err = api.Write(h_client, h_hw, msg)
      if err != TLIN_ERROR_OK:
        sys.stderr.write(f'[LIN][PEAK] LIN_Write failed: {err}\n')
        time.sleep(0.1)
      next_t += period_s
      delay = max(0.0, next_t - time.monotonic())
      time.sleep(delay)

    sys.stderr.write('[LIN][PEAK] TX stopped by signal.\n')

  finally:
    _cleanup()

  sys.exit(0)


if __name__ == '__main__':
  main()
