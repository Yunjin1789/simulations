import socket
import struct
import sys
import argparse

# UDP Multicast 세팅
MCAST_GRP = '224.1.1.1'
MCAST_PORT = 9999

CMD_SET = 0xA1       # payload[0]
BROADCAST_CAN_ID = 0x7DF


def main():
    ap = argparse.ArgumentParser(description='UDP multicast ECU slave (CAN-ID framing only)')
    ap.add_argument('ecu_id', help='ECU short id for logs (e.g., 0x21)')
    ap.add_argument('--rx-id', default='0x650', help='CAN-ID to accept (hex)')
    ap.add_argument('--broadcast-id', default='0x7DF', help='Broadcast CAN-ID (hex), default 0x7DF')
    args = ap.parse_args()

    ecu_id = int(args.ecu_id, 0)
    rx_id = int(args.rx_id, 0)
    bcast_id = int(args.broadcast_id, 0)

    # Create UDP socket and join multicast group
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(('', MCAST_PORT))
    except OSError as e:
        print('Bind failed:', e)
        sys.exit(1)

    mreq = struct.pack('4s4s', socket.inet_aton(MCAST_GRP), socket.inet_aton('0.0.0.0'))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    print(f'ECU 0x{ecu_id:02X} joined {MCAST_GRP}:{MCAST_PORT} (CAN-ID mode), waiting for CTO...')

    # Receive one packet and process
    data, addr = sock.recvfrom(1024)
    if not data:
        print('No data received')
        return

    if len(data) < 10:
        print('Frame too short (expected 2+8 bytes):', data)
        return
    can_id = struct.unpack('>H', data[0:2])[0]
    if can_id != rx_id and can_id != bcast_id:
        print(f'Ignored CAN_ID 0x{can_id:03X} (expect 0x{rx_id:03X} or bcast 0x{bcast_id:03X})')
        return
    payload = data[2:10]
    if payload[0] != CMD_SET:
        print(f'Ignored CMD 0x{payload[0]:02X} for CAN_ID 0x{can_id:03X}')
        return
    var_id = payload[1]
    val = struct.unpack('>f', payload[2:6])[0]
    target = 'BCAST' if can_id == bcast_id else f'0x{can_id:03X}'
    print(f'Applied SET (CAN_ID {target}) on ECU 0x{ecu_id:02X}: var=0x{var_id:02X} value={val} (from {addr})')
    sock.close()


if __name__ == '__main__':
    main()
