"""Pure-stdlib kernel Unix-domain-socket peer credential extraction (Darwin & Linux).

Shared SSOT across Zone 1 (UdsGatewayBridgeServer) and Zone 2 (Control Plane UDS).
"""

from __future__ import annotations

import socket
import struct
import sys
from dataclasses import dataclass

_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_LOCAL_PEERPID = 0x002
_XUCRED_SIZE = 76
_XUCRED_MAX_NGROUPS = 16
_SO_PEERCRED = 17


@dataclass(frozen=True)
class PeerCredentials:
    uid: int
    gid: int
    pid: int


def extract_peer_credentials(connection: socket.socket) -> PeerCredentials:
    """Read verified kernel peer (uid, gid, pid) from a connected Unix domain socket."""
    if sys.platform == "darwin":
        raw_cred = connection.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED_SIZE)
        if len(raw_cred) < 16:
            raise ValueError("Incomplete Darwin peer credential structure")
        version, uid, ngroups = struct.unpack_from("=IIh", raw_cred, 0)
        if version != 0 or not 1 <= ngroups <= _XUCRED_MAX_NGROUPS:
            raise ValueError("Unsupported Darwin peer credential version")
        (gid,) = struct.unpack_from("=I", raw_cred, 12)
        raw_pid = connection.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID, 4)
        if len(raw_pid) != 4:
            raise ValueError("Incomplete Darwin peer PID structure")
        (pid,) = struct.unpack("=i", raw_pid)
    elif sys.platform.startswith("linux"):
        raw = connection.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, 12)
        if len(raw) != 12:
            raise ValueError("Incomplete peer credential structure")
        pid, uid, gid = struct.unpack("=iII", raw)
    else:
        raise ValueError(
            f"Kernel Unix socket peer credentials unsupported on {sys.platform}"
        )
    if pid <= 0 or uid < 0 or gid < 0:
        raise ValueError("Kernel reported invalid peer credentials")
    return PeerCredentials(uid=int(uid), gid=int(gid), pid=int(pid))


__all__ = ["PeerCredentials", "extract_peer_credentials"]
