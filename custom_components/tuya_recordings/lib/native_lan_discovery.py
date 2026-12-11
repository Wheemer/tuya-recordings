"""Bounded foreground LAN discovery matching GwBroadcastMonitorService."""

import ipaddress
import json
import select
import socket
import struct
import time
from contextlib import ExitStack

import tinytuya
from tinytuya.scanner import get_ip_to_broadcast

# GwBroadcastMonitorService offsets subnet discovery by three seconds;
# native SendBroadcast sleeps 6000ms between sends, not before stopping.
_BROADCAST_INTERVAL = 6.0
_DISCOVERY_WINDOW = 12.0
_SUBNET_OFFSET = 3.0


def _lan_interface(address: str):
    """Resolve the concrete Linux interface and subnet; never fall back wide."""
    if not hasattr(socket, "SO_BINDTODEVICE"):
        raise OSError("Interface-scoped LAN discovery is not supported")
    try:
        import fcntl
    except ImportError as error:
        raise OSError("Interface-scoped LAN discovery requires Linux") from error

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        for _index, name in socket.if_nameindex():
            request = struct.pack("256s", name.encode()[:15])
            try:
                result = fcntl.ioctl(probe.fileno(), 0x8915, request)
                if socket.inet_ntoa(result[20:24]) != address:
                    continue
                mask = fcntl.ioctl(probe.fileno(), 0x891B, request)
                return name, ipaddress.ip_network((address, socket.inet_ntoa(mask[20:24])), strict=False)
            except OSError:
                continue
    raise OSError("LAN discovery interface could not be resolved")


def find_lan_device(device_id: str) -> dict:
    """Listen before sending command 37 to limited and subnet broadcasts."""
    with ExitStack() as stack:
        listeners = []
        networks = {}
        senders = []
        for address in dict.fromkeys(get_ip_to_broadcast().values()):
            try:
                local = ipaddress.ip_address(address)
            except ValueError:
                continue
            if local.version != 4 or not local.is_private or local.is_loopback or local.is_unspecified:
                continue
            interface, network = _lan_interface(address)
            if not network.is_private:
                continue
            broadcast = str(network.broadcast_address)
            for destination in {address, broadcast, "255.255.255.255"}:
                for port in (6666, 6667, 7000):
                    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    stack.callback(listener.close)
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    # Linux treats a limited-broadcast bind like ANY. Pin the
                    # socket to its interface before bind, or fail closed.
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
                    try:
                        listener.bind((destination, port))
                    except OSError:
                        continue
                    listeners.append(listener)
                    networks[listener] = network
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            stack.callback(sender.close)
            sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sender.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
            try:
                sender.bind((address, 0))
            except OSError:
                continue
            data = json.dumps({"ip": address, "from": "app"}, separators=(",", ":")).encode()
            message = tinytuya.TuyaMessage(0, 37, None, data, 0, True, tinytuya.PREFIX_6699_VALUE, True)
            payload = tinytuya.pack_message(message, hmac_key=tinytuya.udpkey)
            senders.append((sender, payload, broadcast))
            try:
                sender.sendto(payload, ("255.255.255.255", 7000))
            except OSError:
                pass
        if not listeners:
            raise OSError("No interface-scoped LAN discovery listener could be opened")
        start = time.monotonic()
        limited_round = 1
        subnet_round = 0
        received = 0
        while received < 512:
            elapsed = time.monotonic() - start
            if elapsed >= _DISCOVERY_WINDOW:
                break
            if elapsed >= limited_round * _BROADCAST_INTERVAL:
                limited_round += 1
                for sender, payload, _broadcast in senders:
                    try:
                        sender.sendto(payload, ("255.255.255.255", 7000))
                    except OSError:
                        pass
            if elapsed >= _SUBNET_OFFSET + subnet_round * _BROADCAST_INTERVAL:
                subnet_round += 1
                for sender, payload, broadcast in senders:
                    if broadcast == "255.255.255.255":
                        continue
                    try:
                        sender.sendto(payload, (broadcast, 7000))
                    except OSError:
                        pass
            delay = min(_DISCOVERY_WINDOW - elapsed, 0.25)
            ready, _, _ = select.select(listeners, (), (), delay)
            for listener in ready:
                raw, peer = listener.recvfrom(65536)
                received += 1
                try:
                    if ipaddress.ip_address(peer[0]) not in networks[listener]:
                        continue
                    header = tinytuya.parse_header(raw)
                    if header.prefix == tinytuya.PREFIX_6699_VALUE:
                        packet = tinytuya.unpack_message(raw, hmac_key=tinytuya.udpkey, no_retcode=None)
                    else:
                        packet = tinytuya.unpack_message(raw)
                    if not packet.crc_good:
                        continue
                    data = json.loads(tinytuya.decrypt_udp(raw))
                    if not isinstance(data, dict) or data.get("gwId", data.get("devId")) != device_id:
                        continue
                    address = ipaddress.ip_address(data.get("ip", peer[0]))
                    version = str(data.get("version", ""))
                    if (address.version != 4 or address not in networks[listener] or address.is_loopback
                            or address.is_unspecified or version not in {"3.1", "3.2", "3.3", "3.4", "3.5"}):
                        continue
                    return {"id": device_id, "ip": str(address), "version": version}
                except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, struct.error, tinytuya.DecodeError):
                    continue
        return {}
