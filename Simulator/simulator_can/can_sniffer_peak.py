#!/usr/bin/env python3
# pyright: reportMissingImports=false
"""
can_sniffer_peak.py — Simple PCAN-Basic CAN sniffer that prints frames to stdout

Output format (one per line):
  CAN 0x<ID> <DLC> <HEX_BYTES>
Example:
  CAN 0x123 8 11 22 33 44 55 66 77 88

Use: py -3 can_sniffer_peak.py --baud 500000 [--channel PCAN_USBBUS1]
This script requires Windows with PCANBasic.dll available.
"""
import argparse
import os
import sys
import time
import platform

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PEAK_INC = os.path.join(_THIS_DIR, 'peakcan_api', 'include')
if _PEAK_INC not in sys.path:
    sys.path.insert(0, _PEAK_INC)

# Ensure native DLL path is available on Windows
_PEAK_NATIVE = os.path.join(_THIS_DIR, 'peakcan_api', 'native', 'x64')
if platform.system() == 'Windows':
    add_dir = getattr(os, 'add_dll_directory', None)
    if add_dir is not None:
        try:
            add_dir(_PEAK_NATIVE)
        except Exception:
            pass
    else:
        os.environ['PATH'] = _PEAK_NATIVE + os.pathsep + os.environ.get('PATH', '')

try:
    from PCANBasic import (
        PCANBasic,
        PCAN_USBBUS1,
        PCAN_MESSAGE_STANDARD,
        PCAN_MESSAGE_EXTENDED,
        PCAN_ERROR_OK,
        PCAN_ERROR_QRCVEMPTY,
        PCAN_BAUD_1M,
        PCAN_BAUD_800K,
        PCAN_BAUD_500K,
        PCAN_BAUD_250K,
        PCAN_BAUD_125K,
        PCAN_BAUD_100K,
        PCAN_BAUD_50K,
    )
except Exception:
    PCANBasic = None  # type: ignore

BAUD_MAP_INT = {
    1000000: PCAN_BAUD_1M if PCANBasic else 0,
    800000: PCAN_BAUD_800K if PCANBasic else 0,
    500000: PCAN_BAUD_500K if PCANBasic else 0,
    250000: PCAN_BAUD_250K if PCANBasic else 0,
    125000: PCAN_BAUD_125K if PCANBasic else 0,
    100000: PCAN_BAUD_100K if PCANBasic else 0,
    50000: PCAN_BAUD_50K if PCANBasic else 0,
}


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument('--channel', default='PCAN_USBBUS1', help='PCAN channel symbol (PCAN_USBBUS1, etc.)')
    ap.add_argument('--baud', type=int, default=500000, help='Bitrate in bps (e.g., 500000)')
    return ap.parse_args()


def main():
    if platform.system() != 'Windows':
        sys.stderr.write('PCAN sniffer requires Windows.\n')
        sys.exit(2)
    if PCANBasic is None:
        sys.stderr.write('PCANBasic.py not found.\n')
        sys.exit(2)
    args = parse_args()
    try:
        channel_handle = getattr(sys.modules['PCANBasic'], args.channel)
    except Exception:
        sys.stderr.write(f'Invalid --channel: {args.channel}\n')
        sys.exit(2)
    baud = BAUD_MAP_INT.get(int(args.baud))
    if not baud:
        sys.stderr.write(f'Unsupported baud: {args.baud}\n')
        sys.exit(2)

    pcan = PCANBasic()
    st = pcan.Initialize(channel_handle, baud)
    if st != PCAN_ERROR_OK:
        err = pcan.GetErrorText(st)[1]
        sys.stderr.write(f'Initialize failed: 0x{int(st):08X} {err.decode("utf-8","ignore") if isinstance(err,(bytes,bytearray)) else err}\n')
        sys.exit(3)
    sys.stderr.write('[CAN][PEAK] Sniffer started.\n')
    try:
        while True:
            st, msg, _ts = pcan.Read(channel_handle)
            if st == PCAN_ERROR_OK:
                # Filter out non-data frames (error/status/RTR) by checking length semantics
                try:
                    can_id = int(msg.ID)
                    dlc = int(msg.LEN)
                    # Build hex tokens
                    data = [int(msg.DATA[i]) & 0xFF for i in range(min(8, dlc))]
                    hex_bytes = ' '.join(f'{b:02X}' for b in data)
                    print(f'CAN 0x{can_id:X} {dlc} {hex_bytes}', flush=True)
                except Exception:
                    pass
            else:
                # Queue empty; short sleep
                time.sleep(0.001)
    except KeyboardInterrupt:
        pass
    finally:
        pcan.Uninitialize(channel_handle)
    sys.exit(0)


if __name__ == '__main__':
    main()
