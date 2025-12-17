import socket
import struct
import time
import argparse

# UDP Multicast 세팅
MCAST_GRP = '224.1.1.1'
MCAST_PORT = 9999

# CAN-style framing over UDP multicast (CAN-ID based only)
# - Fixed 8-byte payload (mimic CAN 2.0B DLC=8)
# - UDP packet: [CAN_ID (2 bytes, BE, 11-bit used)] + [Payload (8 bytes)]
# - Payload layout for SET command:
#   Byte0 = CMD_SET (0xA1)
#   Byte1 = var_id (0..255)
#   Byte2..5 = float32 BE value
#   Byte6..7 = reserved 0x00

CMD_SET = 0xA1
BROADCAST_CAN_ID = 0x7DF  # Common OBD broadcast ID for demo


def parse_can_id(s: str) -> int:
    if s.lower() == 'broadcast':
        return BROADCAST_CAN_ID
    return int(s, 0)


def main():
    p = argparse.ArgumentParser(description='UDP multicast CTO sender (tool/master) - CAN-ID framing')
    p.add_argument('--var', required=True, help='variable id (e.g., 0x11)')
    p.add_argument('--value', required=True, help='float value (e.g., 55.5)')
    p.add_argument('--repeat', type=int, default=3, help='send repeats to mitigate UDP loss (default 3)')
    p.add_argument('--interval', type=float, default=0.1, help='interval between repeats in seconds (default 0.1)')
    p.add_argument('--can-id', default='broadcast', help="target CAN-ID (hex like 0x650) or 'broadcast' (0x7DF)")
    args = p.parse_args()

    var_id = int(args.var, 0)
    value = float(args.value)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack('b', 1))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)

    # Build CAN-ID framed 8-byte payload
    if not (0 <= var_id <= 0xFF):
        raise SystemExit('var id must be 0..255 for CAN 8-byte frame')
    value_bytes = struct.pack('>f', value)
    payload = struct.pack('>BB4s2s', CMD_SET, var_id, value_bytes, b'\x00\x00')
    can_id = parse_can_id(args.can_id) if isinstance(args.can_id, str) else args.can_id
    header = struct.pack('>H', can_id & 0x7FF)  # 11-bit for classic CAN demo
    pkt = header + payload

    print(f'Sending CTO via UDP multicast to {MCAST_GRP}:{MCAST_PORT} -> CAN_ID=0x{can_id:03X}, var=0x{var_id:02X}, value={value}')
    for i in range(max(1, args.repeat)):
        sock.sendto(pkt, (MCAST_GRP, MCAST_PORT))
        if i < args.repeat - 1:
            time.sleep(args.interval)
    sock.close()


if __name__ == '__main__':
    main()