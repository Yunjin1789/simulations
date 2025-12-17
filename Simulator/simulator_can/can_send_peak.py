import argparse
import sys
import os
import time
import platform
from typing import Optional

# Allow importing PCANBasic.py from bundled include folder
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PEAK_INC = os.path.join(_THIS_DIR, 'peakcan_api', 'include')
if _PEAK_INC not in sys.path:
    sys.path.insert(0, _PEAK_INC)

try:
    from PCANBasic import (
        PCANBasic,
        TPCANMsg,
        PCAN_USBBUS1,
        PCAN_MESSAGE_STANDARD,
        PCAN_MESSAGE_EXTENDED,
        PCAN_BAUD_1M,
        PCAN_BAUD_800K,
        PCAN_BAUD_500K,
        PCAN_BAUD_250K,
        PCAN_BAUD_125K,
        PCAN_BAUD_100K,
        PCAN_BAUD_50K,
        PCAN_ERROR_OK,
    )
except Exception as e:
    PCANBasic = None  # type: ignore


BAUD_MAP = {
    '1M': PCAN_BAUD_1M if PCANBasic else 0,
    '800K': PCAN_BAUD_800K if PCANBasic else 0,
    '500K': PCAN_BAUD_500K if PCANBasic else 0,
    '250K': PCAN_BAUD_250K if PCANBasic else 0,
    '125K': PCAN_BAUD_125K if PCANBasic else 0,
    '100K': PCAN_BAUD_100K if PCANBasic else 0,
    '50K': PCAN_BAUD_50K if PCANBasic else 0,
}


def parse_bytes(hex_str: str) -> bytes:
    s = hex_str.replace('0x', '').replace('0X', '').replace(' ', '')
    if len(s) == 0:
        raise ValueError('hex string cannot be empty')
    if len(s) % 2 != 0:
        raise ValueError('hex string must have even length')
    b = bytes.fromhex(s)
    if len(b) > 8:
        raise ValueError('must provide at most 8 bytes')
    return b


def pad_to_8(data: bytes, pad_byte: int = 0x00) -> bytes:
    if len(data) >= 8:
        return data[:8]
    return data + bytes([pad_byte]) * (8 - len(data))


def get_baud(value: str):
    v = value.upper()
    if v in BAUD_MAP:
        return BAUD_MAP[v]
    raise SystemExit(f'Unsupported baud: {value}. Choices: {", ".join(BAUD_MAP.keys())}')


def main():
    if platform.system() != 'Windows':
        print('This script requires Windows with PCANBasic.dll')
        sys.exit(2)
    if PCANBasic is None:
        print('PCANBasic.py not found. Expected at can_simulator/peakcan_api/include/PCANBasic.py')
        sys.exit(2)

    ap = argparse.ArgumentParser(description='PCAN-Basic CAN sender (continuous)')
    ap.add_argument('--channel', default='PCAN_USBBUS1', help='PCAN channel name (e.g., PCAN_USBBUS1)')
    ap.add_argument('--baud', default='500K', help='Bitrate: 1M,800K,500K,250K,125K,100K,50K')
    ap.add_argument('--can-id', required=True, help='CAN-ID (11-bit or 29-bit, hex)')
    ap.add_argument('--extended', action='store_true', help='Send as 29-bit extended frame')
    ap.add_argument('--data', required=True, help='hex payload (1..8 bytes), spaces and 0x allowed')
    ap.add_argument('--period-ms', type=float, required=True, help='send period in milliseconds (e.g., 100 for 10 Hz)')
    ap.add_argument('--pad-fill', default='00', help='pad byte for payload shorter than 8 (hex byte, default 00)')
    args = ap.parse_args()

    # Resolve channel symbol from PCANBasic module (default PCAN_USBBUS1)
    try:
        channel_handle = getattr(sys.modules['PCANBasic'], args.channel)
    except Exception:
        print(f'Invalid --channel: {args.channel}. Use PCAN_USBBUS1, PCAN_USBBUS2, ...')
        sys.exit(2)

    can_id = int(args.can_id, 0)
    raw = parse_bytes(args.data)
    try:
        pad_byte = int(args.pad_fill, 16) & 0xFF
    except Exception:
        raise SystemExit('Invalid --pad-fill, must be hex like 00 or FF')
    payload = pad_to_8(raw, pad_byte)

    pcan = PCANBasic()
    baud = get_baud(args.baud)

    # Initialize channel
    status = pcan.Initialize(channel_handle, baud)
    if status != PCAN_ERROR_OK:
        err, txt = pcan.GetErrorText(status)
        print(f'Initialize failed: 0x{status:08X} {txt.decode("utf-8", "ignore") if isinstance(txt, (bytes, bytearray)) else txt}')
        sys.exit(1)

    # Build message
    msg = TPCANMsg()
    msg.ID = can_id
    msg.MSGTYPE = PCAN_MESSAGE_EXTENDED if args.extended else PCAN_MESSAGE_STANDARD
    msg.LEN = len(payload)
    for i, b in enumerate(payload):
        msg.DATA[i] = b

    interval = max(0.0, args.period_ms) / 1000.0

    try:
        frame_type = 'EXT' if args.extended else 'STD'
        print(f'[PCAN TX] {args.channel} {args.baud} id=0x{can_id:X}({frame_type}) data={payload.hex()} every {args.period_ms} ms (Ctrl-C to stop)')
        while True:
            st = pcan.Write(channel_handle, msg)
            if st != PCAN_ERROR_OK:
                err, txt = pcan.GetErrorText(st)
                print(f'Write error: 0x{st:08X} {txt.decode("utf-8", "ignore") if isinstance(txt, (bytes, bytearray)) else txt}')
            if interval > 0:
                time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        pcan.Uninitialize(channel_handle)


if __name__ == '__main__':
    main()
