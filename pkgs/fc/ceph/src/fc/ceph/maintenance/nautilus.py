"""Configure pools on Ceph storage servers according to the directory."""

import re
import socket
import subprocess
import sys
import time
import traceback
from subprocess import CalledProcessError

import fc.util.directory
from fc.ceph.api import ORCHESTRATION_POOL_NAME, Cluster, Pools
from fc.ceph.maintenance import noup_workaround
from fc.ceph.maintenance.images_nautilus import (
    load_vm_images as load_vm_images_task,
)
from fc.ceph.util import run


class ResourcegroupPoolEquivalence(object):
    """Ensure that required Ceph pools exist."""

    REQUIRED_POOLS = ["rbd", "rbd.hdd", ORCHESTRATION_POOL_NAME]

    def __init__(self, directory, cluster):
        self.directory = directory
        self.pools = Pools(cluster)

    def actual(self):
        return set(p for p in self.pools.names())

    def ensure(self) -> int:
        status_code = 0
        exp = set(self.REQUIRED_POOLS)
        act = self.actual()
        for pool in exp - act:
            print("creating pool {}".format(pool))
            try:
                self.pools.create(pool)
            except CalledProcessError:
                print(
                    "The following error occured at pool creation:",
                    file=sys.stderr,
                )
                traceback.print_exc()
                print("Continuing...", file=sys.stderr)
                status_code = 12

        orchestration = self.pools[ORCHESTRATION_POOL_NAME]
        try:
            orchestration.size = 5
        except ValueError as e:
            print(
                str(e),
                f"Keeping previous size for pool {orchestration.name}.",
                sep="\n",
            )
        orchestration.cluster.ceph(
            "osd", "pool", "application",
            "enable", orchestration.name, "orchestration",
        )  # fmt: skip

        for pool in self.pools:
            pool.ensure_balanceable()

        return status_code


class VolumeDeletions(object):
    """Ensure that the volumes of deleted VMs are correctly removed."""

    ORCHESTRATION_LOCK_NAMESPACE = "node"

    def __init__(self, directory, cluster):
        self.directory = directory
        self.cluster = cluster
        self.pools = Pools(self.cluster)

    def ensure(self) -> int:
        status_code = 0
        lock_pool = self.pools.rados_lock_pool()
        deletions = self.directory.deletions("vm")
        for name, node in list(deletions.items()):
            print(name, node)
            if "hard" not in node["stages"]:
                continue
            for pool in self.pools:
                try:
                    images = list(pool.images)
                except KeyError:
                    # The pool doesn't exist. Ignore. Nothing to delete anyway.
                    continue

                for image in ["{}.root", "{}.swap", "{}.tmp", "{}.cidata"]:
                    image = image.format(name)
                    base_image = None
                    for rbd_image in images:
                        if rbd_image.image != image:
                            continue
                        if not rbd_image.snapshot:
                            base_image = rbd_image
                            continue
                        # This is a snapshot of the volume itself.
                        print(
                            "Purging snapshot {}/{}@{}".format(
                                pool.name, image, rbd_image.snapshot
                            )
                        )
                        try:
                            pool.snap_rm(rbd_image)
                        except CalledProcessError:
                            print(
                                "The following error occured at snapshot deletion:",
                                file=sys.stderr,
                            )
                            traceback.print_exc()
                            status_code = max(status_code, 10)
                            print("Continuing...", file=sys.stderr)

                    if base_image is None:
                        continue
                    print("Purging volume {}/{}".format(pool.name, image))
                    try:
                        pool.image_rm(base_image)
                    except CalledProcessError:
                        print(
                            "The following error occured at volume deletion:",
                            file=sys.stderr,
                        )
                        traceback.print_exc()
                        status_code = max(status_code, 11)
                        print("Continuing...", file=sys.stderr)

            # ensure that advisory lock objects also get cleaned upon
            # vm deletion
            if lock_pool:
                objects = lock_pool.object_list(
                    self.ORCHESTRATION_LOCK_NAMESPACE
                )
                if name not in objects:
                    continue

                print(
                    "Deleting rados lock object: pool={}, namespace={}, object={}".format(
                        lock_pool.name,
                        self.ORCHESTRATION_LOCK_NAMESPACE,
                        name,
                    )
                )
                try:
                    lock_pool.object_remove(
                        self.ORCHESTRATION_LOCK_NAMESPACE, name
                    )
                except CalledProcessError:
                    print(
                        "The following error occurred at lock object deletion:",
                        file=sys.stderr,
                    )
                    traceback.print_exc()
                    status_code = max(status_code, 12)
                    print("Continuing...", file=sys.stderr)

        return status_code


def get_host_crush_buckets() -> tuple[set[str], set[str]]:
    """Return  the names of the crush buckets that correspond with the
    host entries of this host as well as their associated OSD IDs.
    """
    hostname = socket.gethostname()
    osd_tree = run.json.ceph("osd", "tree")

    osds: set[str] = set()

    # Find the host entries in the crush map associated with this host
    host_map_entries = set()
    for node in osd_tree["nodes"]:
        if node["type"] != "host":
            continue
        if node["name"].split("-")[0] != hostname:
            continue
        host_map_entries.add(node["name"])
        osds.update(map(str, node["children"]))

    return host_map_entries, osds


def filter_noup_osds(osd_ids: set[str]) -> set[str]:
    """Filters the input set of OSD IDs to return only the OSDs that currently
    have a NOUP flag."""
    matched_noup_osds = set()
    ceph_health = run.json.ceph("health", "detail")

    match_fmt = re.compile(r"^osd.(?P<osdid>\d+) has flags noup$")
    try:
        for detail in ceph_health["checks"]["OSD_FLAGS"]["detail"]:
            if match_result := match_fmt.match(detail["message"]):
                matched_noup_osds.add(match_result.group("osdid"))
    except KeyError:
        # no such health warning issued
        pass
    return matched_noup_osds & osd_ids


class MaintenanceTasks(object):
    """Controller that holds a number of maintenance-related methods."""

    # the names of warnings that shall not prevent hosts from entering maintenance
    IGNORED_WARNINGS = [
        "PG_NOT_DEEP_SCRUBBED",
        "PG_NOT_SCRUBBED",
        "LARGE_OMAP_OBJECTS",
        "MANY_OBJECTS_PER_PG",
    ]

    RBDLOCK_TIMEOUT_SECS = 30
    UNLOCK_MAX_RETRIES = 5

    def check_cluster_maintenance(self, status: dict) -> bool:
        """Takes the ceph cluster status information as a dict,
        returns True if the cluster is clean enough for doing maintenance operations.
        """
        overall_status = status["status"]
        if overall_status == "HEALTH_OK":
            # cluster healthy, everything is fine
            return True
        elif overall_status == "HEALTH_WARN":
            # there are warnings, but maybe only ones we can ignore?
            triggered_checks = status["checks"]
            for check_name in self.IGNORED_WARNINGS:
                try:
                    triggered_checks.pop(check_name)
                except KeyError:
                    # this is fine, non-active acceptable warnings can be ignored
                    pass
            return True if len(triggered_checks) == 0 else False
        else:
            return False

    def load_vm_images(self) -> int:
        return load_vm_images_task()

    def purge_old_snapshots(self) -> int:
        status_code = 0
        pools = Pools(Cluster())
        for pool in pools:
            for image in pool.images:
                if image.is_outdated_snapshot:
                    print(
                        "removing snapshot {}/{}".format(pool.name, image.name)
                    )
                    try:
                        pool.snap_rm(image)
                    except CalledProcessError:
                        print(
                            "The following error occured at snapshot deletion:",
                            file=sys.stderr,
                        )
                        traceback.print_exc()
                        status_code = 13
                        print("Continuing...", file=sys.stderr)

        return status_code

    def clean_deleted_vms(self) -> int:
        ceph = Cluster()
        directory = fc.util.directory.connect()
        volumes = VolumeDeletions(directory, ceph)
        volume_statuscode = volumes.ensure()
        rpe = ResourcegroupPoolEquivalence(directory, ceph)
        rpe_statuscode = rpe.ensure()
        return max(volume_statuscode, rpe_statuscode)

    def _query_maintenance_lock(
        self, lock_name: str
    ) -> tuple[str | None, str | None]:
        try:
            lockers = run.json.rbd(
                "lock",
                "list",
                f"rbd/{lock_name}",
                timeout=self.RBDLOCK_TIMEOUT_SECS,
            )
        except subprocess.CalledProcessError:
            run.rbd("create", "--size", "1", f"rbd/{lock_name}")
            return None, None

        if len(lockers) > 1:
            raise RuntimeError("cannot handle multiple (shared) locks", lockers)

        if lockers:
            locker = lockers[0]
            return locker["id"], locker["locker"]
        else:
            return None, None

    def lock(self, lock_name: str):
        hostname = socket.gethostname()

        try:
            # Aquire the maintenance lock
            tag, _ = self._query_maintenance_lock(lock_name)
            if tag != hostname:
                # fmt: off
                run.rbd("lock", "add", f"rbd/{lock_name}", hostname,
                    timeout=self.RBDLOCK_TIMEOUT_SECS,
                )
                # fmt: on
        # locking can block on a busy cluster, causing the whole agent (and all other
        # agent operations waiting for the global agent lock) to be stuck
        except subprocess.TimeoutExpired:
            # We cannot know whether the lock has succeeded despite the timeout, so
            # attempt an unlock again.
            self.leave()
            sys.exit(75)  # EXIT_TEMPFAIL, fc-agent might retry
        # already locked by someone else
        except subprocess.CalledProcessError:
            sys.exit(75)  # EXIT_TEMPFAIL, fc-agent might retry

    def enter(self):
        self.lock(".maintenance")

        # Check that the cluster is fully healhty
        cluster_status = run.json.ceph("health")
        if not self.check_cluster_maintenance(cluster_status):
            print(
                f"Can not enter maintenance: "
                f"Ceph status is {cluster_status['status']}."
            )
            # when postponing the maintenance, do not leave a stale lock around in case
            # e.g. the machine failing before the next maintenance attempt.
            # This also sets our own OSDs `up` again, in case they might have
            # been the culprit behind the unhealthy status.
            self.leave()
            # 69 signals to postpone the maintenance, triggering a leave in fc-agent
            sys.exit(69)

        # Prohibit OSD traffic by marking them down and flagging them to
        # not automatically return.
        try:
            _, osd_ids = get_host_crush_buckets()
            if osd_ids:
                run.ceph("osd", "set-group", "noup", *sorted(osd_ids))
                run.ceph("osd", "down", *sorted(osd_ids))
        except Exception:
            # `leave` is necessary once we started setting OSDs noup/ down,
            # as down OSDs will cause the next lock-time health check to fail
            self.leave()
            sys.exit(75)  # EXIT_TEMPFAIL, fc-agent might retry

    def unlock(self, lock_name: str):
        hostname = socket.gethostname()
        last_exc = None
        for _ in range(self.UNLOCK_MAX_RETRIES):
            try:
                tag, locker = self._query_maintenance_lock(lock_name)
                if not tag:
                    break
                if tag != hostname:
                    break

                # fmt: off
                run.rbd("lock", "remove", f"rbd/{lock_name}", hostname, locker,
                    timeout=self.RBDLOCK_TIMEOUT_SECS,
                )
                # fmt: on
            except subprocess.TimeoutExpired as e:
                print(f"WARNING: Maintenance leave timed out at {e.cmd}.")
                last_exc = e
                time.sleep(
                    self.RBDLOCK_TIMEOUT_SECS / 5
                )  # cooldown time for cluster
                continue
            break
        else:
            print(
                "WARNING: All maintenance leave attempts have timed out, "
                "the cluster might not be properly unlocked."
            )
            # deliberately re-raise the exception, as this situation shall be checked by
            # an operator
            raise (
                last_exc
                if last_exc
                else RuntimeError("Ceph cluster maintenance unlock failed")
            )

    def leave(self):
        _, osd_ids = get_host_crush_buckets()

        noup_osds = sorted(filter_noup_osds(osd_ids))
        for osd_id in noup_osds:
            # remove noup flags in a staggered fashion, to reduce peering storm
            run.ceph("osd", "unset-group", "noup", str(osd_id))
            time.sleep(15)

        if noup_osds and noup_workaround.run() != 0:
            raise RuntimeError("noup-workaround failed, PGs may still be stuck")

        self.unlock(".maintenance")
