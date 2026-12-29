from __future__ import annotations

import contextlib
from dataclasses import dataclass
import os
import pathlib
import signal
from typing import Any, Generator
from xml.etree import ElementTree

import truenas_os
from truenas_os_pyutils.namespace import idmap_userns
from truenas_pynetif.address.get_links import get_link
from truenas_pynetif.address.link import set_link_mtu
from truenas_pynetif.address.netlink import netlink_route

from ... import runtime
from ...error import Error
from ...libvirtd.connection import Connection
from ..base.domain import BaseDomain
from ..lifecycle import wait_for_shutdown
from .configuration import ContainerDomainConfiguration
from .xml import ContainerDomainXmlGenerator


class ContainerDomain(BaseDomain):
    xml_generator_class = ContainerDomainXmlGenerator

    configuration: ContainerDomainConfiguration

    @contextlib.contextmanager
    def run(self) -> Generator[ContainerDomainContext, None, None]:
        root = self.configuration.root
        idmapped_root = None
        if idmap := self.configuration.idmap:
            # Prevent `Failure in libvirt_lxc startup: Failed to create /mnt/tank/container/.oldroot: Permission denied`
            (pathlib.Path(self.configuration.root) / ".oldroot").mkdir(mode=0o0755, exist_ok=True)

            idmapped_root = os.path.join(runtime.ROOTFS_RUNTIME_ROOT, self.configuration.uuid)
            os.makedirs(idmapped_root, exist_ok=True)

            uid_map = [
                truenas_os.create_idmap_mapping(item.start, item.target, item.count)
                for item in idmap.uid
            ]
            gid_map = [
                truenas_os.create_idmap_mapping(item.start, item.target, item.count)
                for item in idmap.gid
            ]

            tree_fd: int | None = None
            attached = False
            try:
                with idmap_userns(uid_map, gid_map) as userns_fd:
                    tree_fd = truenas_os.open_tree(
                        path=self.configuration.root,
                        flags=truenas_os.OPEN_TREE_CLONE | truenas_os.OPEN_TREE_CLOEXEC,
                    )
                    # Kernel rejects combining MOUNT_ATTR_IDMAP with a
                    # propagation change in a single mount_setattr call,
                    # so apply them in sequence on the still-detached tree.
                    truenas_os.mount_setattr(
                        path="",
                        dirfd=tree_fd,
                        attr_set=truenas_os.MOUNT_ATTR_IDMAP,
                        userns_fd=userns_fd,
                        flags=truenas_os.AT_EMPTY_PATH,
                    )
                    truenas_os.mount_setattr(
                        path="",
                        dirfd=tree_fd,
                        propagation=truenas_os.MS_SLAVE,
                        flags=truenas_os.AT_EMPTY_PATH,
                    )
                    truenas_os.move_mount(
                        from_path="",
                        from_dirfd=tree_fd,
                        to_path=idmapped_root,
                        flags=truenas_os.MOVE_MOUNT_F_EMPTY_PATH,
                    )
                    attached = True
                root = idmapped_root
            except OSError as e:
                raise Error(f"Unable to set up idmapped root: {e}") from None
            finally:
                if tree_fd is not None:
                    os.close(tree_fd)
                if not attached:
                    # Symmetric with FilesystemDevice's failure path: leave no
                    # half-created dir for the startup reconcile to mop up.
                    runtime.cleanup_for_uuid(self.configuration.uuid)

        try:
            yield ContainerDomainContext(root=root)
        finally:
            if idmapped_root is not None:
                # Best-effort. The authoritative reconciler is
                # runtime.cleanup_for_uuid (called from the STOPPED event
                # callback in DomainManager), so a failure here must not
                # raise -- otherwise it would mask a more interesting
                # upstream error and prevent siblings' cleanup.
                runtime.umount_and_rmdir(idmapped_root)

    def post_start(self, libvirt_domain: Any) -> None:
        # A container NIC on a bridge is a pair of linked interfaces. One end goes into the
        # container. The other end stays on TrueNAS and joins the bridge.
        #
        # libvirt does not set an MTU on either end, so both start at the kernel default of 1500.
        # For a VM, libvirt copies the bridge MTU to the interface it adds to the bridge. The
        # libvirt container driver is missing that step and also ignores <mtu> in the interface
        # XML. This is a gap in upstream libvirt, so we close it here.
        #
        # Without this, the kernel drops frames larger than 1500 going to or from the container,
        # even when the bridge allows more. This must run after start because libvirt creates
        # the pair while it starts the container. The end inside the container is left alone.
        # Its MTU is set from inside the container, the same as for a VM.
        root = ElementTree.fromstring(libvirt_domain.XMLDesc())
        with netlink_route() as sock:
            for interface in root.iterfind("devices/interface[@type='bridge']"):
                source = interface.find("source[@bridge]")
                target = interface.find("target[@dev]")
                if source is None or target is None:
                    continue

                mtu = get_link(sock, source.attrib["bridge"]).mtu
                veth = get_link(sock, target.attrib["dev"])
                if veth.mtu != mtu:
                    set_link_mtu(sock, mtu, index=veth.index)

    def pid(self) -> int | None:
        pid_path = f"/var/run/libvirt/lxc/{self.configuration.uuid}.pid"
        with contextlib.suppress(FileNotFoundError):
            # Do not make a stat call to check if file exists or not
            with open(pid_path, "r") as f:
                pid = int(f.read())

            with open(f"/proc/{pid}/task/{pid}/children") as f:
                return int(f.read().split()[0])
        return None

    def shutdown(self, connection: Connection, libvirt_domain: Any, shutdown_timeout: int) -> None:
        comm = None
        pid = self.pid()
        if pid is not None:
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                with open(f"/proc/{pid}/comm") as f:
                    comm = f.read().strip()

        if comm == "systemd":
            # systemd 258 and later versions have no initctl FIFO. The libvirt LXC driver ignores the shutdown request
            # for a container that has no initctl FIFO.
            # In order to shut down such a container one can send `SIGRTMIN+4` (systemd will start `poweroff.target`)
            libvirt_domain.sendProcessSignal(1, signal.SIGRTMIN + 4, 0)
            wait_for_shutdown(connection, libvirt_domain, shutdown_timeout)
            return

        super().shutdown(connection, libvirt_domain, shutdown_timeout)

    def undefine(self, libvirt_domain: Any) -> None:
        libvirt_domain.undefine()


@dataclass
class ContainerDomainContext:
    root: str
