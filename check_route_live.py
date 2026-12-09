"""Mirror the Storage B route into a private BMv2 instance on pc162."""

import argparse
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import grpc
import p4runtime_sh.shell as sh

PREFIX = "fdcc:23fc:1f15:2508::/64"
TRANSIT = "vlan2506"
PORT = 2  # Logical transit port for the lab pipeline.
TABLE = "Routing.ipv6_lpm"
ACTION = "Routing.forward"
FIELD = "hdr.ipv6.dstAddr"


@dataclass(frozen=True)
class Route:
    gateway: str
    source_mac: str
    dest_mac: str


class NeighborPending(Exception):
    pass


def ip_json(*args):
    return json.loads(subprocess.check_output(["ip", "-6", "-j", *args], text=True))


def neighbor_mac(gateway):
    rows = ip_json("neigh", "show", "to", gateway, "dev", TRANSIT)
    if len(rows) == 1 and not {"FAILED", "INCOMPLETE"}.intersection(rows[0].get("state", [])):
        return rows[0].get("lladdr")
    return None


def read_route():
    routes = ip_json("route", "show", "exact", PREFIX, "proto", "bgp")
    if not routes:
        return None
    if len(routes) != 1 or routes[0].get("dst") != PREFIX or routes[0].get("dev") != TRANSIT:
        raise RuntimeError(f"Expected one BGP route for {PREFIX} via {TRANSIT}. Found {routes}")
    gateway = routes[0].get("gateway")
    if not gateway:
        raise RuntimeError(f"No next-hop address in {routes[0]}")
    dest = neighbor_mac(gateway)
    if not dest:
        address = ipaddress.IPv6Address(gateway)
        target = f"{gateway}%{TRANSIT}" if address.is_link_local else gateway
        subprocess.run(["ping", "-6", "-I", TRANSIT, "-c", "1", "-W", "2", target],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        dest = neighbor_mac(gateway)
        if not dest:
            raise NeighborPending(f"Waiting for the MAC of {gateway} on {TRANSIT}.")
    source = Path("/sys/class/net", TRANSIT, "address").read_text().strip()
    return Route(gateway, source, dest)


def table_key():
    query = sh.TableEntry(TABLE)
    query.match[FIELD] = PREFIX
    return query


def read_entry():
    rows = list(table_key().read())
    if not rows:
        return None
    if len(rows) != 1:
        raise RuntimeError(f"Expected one table entry, received {len(rows)}")
    row = rows[0]
    lpm = row.match[FIELD].lpm
    network = ipaddress.IPv6Network((int.from_bytes(lpm.value, "big"), lpm.prefix_len))
    if str(network) != PREFIX:
        raise RuntimeError(f"Unexpected prefix from P4Runtime: {row}")
    return row


def matches_route(entry, route):
    if route is None:
        return entry is None
    if entry is None or entry.action.action_name != ACTION:
        return False
    expected = {"port": PORT, "srcMac": int(route.source_mac.replace(":", ""), 16),
                "dstMac": int(route.dest_mac.replace(":", ""), 16)}
    return all(int.from_bytes(entry.action[name].value, "big") == value
               for name, value in expected.items())


def reconcile(route):
    current = read_entry()
    if matches_route(current, route):
        return
    if route is None:
        table_key().delete()
    else:
        entry = table_key()(action=ACTION)
        entry.action["srcMac"] = route.source_mac
        entry.action["dstMac"] = route.dest_mac
        entry.action["port"] = str(PORT)
        if current is None:
            entry.insert()
        else:
            entry.modify()
    if not matches_route(read_entry(), route):
        raise RuntimeError(f"P4Runtime readback did not match Linux for {PREFIX}")


def report(route):
    if route is None:
        print(f"ABSENT   {PREFIX} in Linux BGP and BMv2", flush=True)
    else:
        print(f"PRESENT  {PREFIX} via {route.gateway} dev {TRANSIT} | BMv2 port {PORT}, "
              f"src {route.source_mac}, dst {route.dest_mac}", flush=True)


def observe(watch):
    if not watch:
        route = read_route()
        if route is None:
            raise RuntimeError(f"No BGP route for {PREFIX}")
        reconcile(route)
        report(route)
        return

    print(f"Watching {PREFIX} on pc162. Waiting for the initial advertised route.", flush=True)
    stages = (True, False, True)
    stage = 0
    last_warning = None
    while stage < len(stages):
        try:
            route = read_route()
        except NeighborPending as exc:
            if str(exc) != last_warning:
                print(str(exc), flush=True)
                last_warning = str(exc)
        else:
            last_warning = None
            reconcile(route)
            if (route is not None) == stages[stage]:
                report(route)
                stage += 1
                if stage == 1:
                    print("Now withdraw the Storage B prefix on pc163.", flush=True)
                elif stage == 2:
                    print("Now re-advertise the Storage B prefix on pc163.", flush=True)
        if stage < len(stages):
            time.sleep(1)


def run_switch(watch):
    program = Path(__file__).resolve().with_name("storage_router.p4")
    with tempfile.TemporaryDirectory(prefix="first-p4-route-") as directory:
        work = Path(directory)
        info, config = work / "router.p4info.txtpb", work / "router.json"
        subprocess.run(["p4c-bm2-ss", "--p4v", "16", "--p4runtime-files", str(info),
                        "-o", str(config), str(program)], cwd=work, check=True)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            target = f"127.0.0.1:{listener.getsockname()[1]}"
        device = os.getpid()
        with (work / "switch.log").open("w+") as log:
            switch = subprocess.Popen(
                ["simple_switch_grpc", "--device-id", str(device), "--no-p4",
                 "--notifications-addr", f"ipc://{work}/notifications.ipc",
                 "--", "--grpc-server-addr", target], cwd=work, stdout=log, stderr=log)
            try:
                with grpc.insecure_channel(target) as channel:
                    grpc.channel_ready_future(channel).result(timeout=12)
                sh.setup(device_id=device, grpc_addr=target, election_id=(0, 1),
                         config=sh.FwdPipeConfig(str(info), str(config)), verbose=False)
                try:
                    observe(watch)
                finally:
                    sh.teardown()
            except BaseException:
                log.seek(0)
                print(log.read(), file=sys.stderr)
                raise
            finally:
                switch.terminate()
                try:
                    switch.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    switch.kill()
                    switch.wait()
    if watch:
        print("PASS: one running BMv2 table followed the BGP withdrawal and re-advertisement.")
    else:
        print("PASS: copied the BGP route into BMv2 and verified the entry through P4Runtime.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true",
                        help="Poll once a second until the route is present, withdrawn, and restored.")
    run_switch(parser.parse_args().watch)
