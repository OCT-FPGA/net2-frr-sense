# NET2 lab: FRR routes in a P4 router

We tested whether a BGP route change affects real packets. Router B advertised one IPv6 prefix, withdrew it, and advertised it again. A Python watcher on Router A copied the selected Linux route into BMv2 through P4Runtime. Router B received **3, 0, and 3** probes in the three phases.

This experiment runs on two Linux hosts. SiteRM was used in an earlier VLAN experiment. The U280 implementation is the next step.

## Code

| File | What it contains |
|---|---|
| [first_p4_route.zip](./first_p4_route.zip) | `storage_router.p4` and `check_route.py` compile a software router, install one prefix and read it back. |
| [check_route_live.py](./check_route_live.py) | Watches the Linux BGP route and updates the running P4 table. |
| [p4_wire.zip](./p4_wire.zip) | `wire_router.p4` forwards the probes. `wire_router.py` attaches BMv2 to the VLANs. `run_probes.sh` changes the advertisement and calls `probe.py` to send and capture packets. |
| [oct-net2-net2_ffr_fw.zip](./oct-net2-net2_ffr_fw.zip) | Carlos’s U280 firmware reference for the hardware step. |

## 1. Prepare two hosts and three VLANs

Use two dedicated Ubuntu 22.04 hosts with sudo. Each has a 40G storage NIC (`eth2`, Linux `enp134s0f0`) and a 100G router NIC (`eth3`, Linux `enp216s0np0`). The VLAN links must exist in the network. The FPGA ports are unused in this run.

The download accompanying the Word notes includes a ready-to-paste profile, `pc162_pc163_profile.py`. These are its six link endpoints:

| VLAN role | Tag in our run | pc162 | pc163 |
|---|---:|---|---|
| Storage A, link1 | 2504 | Router A, 100G, 10.10.1.1 | Storage A, 40G, 10.10.1.2 |
| Storage B, link2 | 2508 | Storage B, 40G, 10.10.2.1 | Router B, 100G, 10.10.2.2 |
| Router transit, link3 | 2506 | Router A, 100G, 10.10.3.1 | Router B, 100G, 10.10.3.2 |

**Both hosts.** Clone the repository using an account with access, or extract the reproduction bundle in your home directory. Use Bash. Set the three tags to the values assigned in your reservation. Keep these variables set while running the setup blocks.

```bash
test -d "$HOME/net2-frr-sense" || git clone https://github.com/OCT-FPGA/net2-frr-sense.git "$HOME/net2-frr-sense"
cd "$HOME/net2-frr-sense"

export A_HOST=pc162 B_HOST=pc163
export TAG_A=2504 TAG_B=2508 TAG_T=2506

ip -d -o link show type vlan
```

**Fresh hosts:** expand the setup below. **Existing lab:** skip the setup block if pc162 already has the BGP route and pc163 can ping Router A from `storage-a`.

<details>
<summary>Fresh-host commands for VLAN interfaces, storage namespaces and FRR</summary>

Run this block on **both hosts** after confirming the assigned tags and NICs. It uses the reservation’s VLAN interfaces if present and can create missing Linux subinterfaces on the reserved links. The FRR configuration applies to this lab session.

```bash
bash -e <<'SH'
: "${TAG_A:?}" "${TAG_B:?}" "${TAG_T:?}" "${A_HOST:?}" "${B_HOST:?}"
if [[ "$TAG_A" == "$TAG_B" || "$TAG_A" == "$TAG_T" || "$TAG_B" == "$TAG_T" ]]; then
  echo "Enter three distinct VLAN tags from the manifest"; exit 1
fi

sudo apt-get update
sudo apt-get install -y frr iproute2 iputils-ping python3

case "$(hostname -s)" in
  "$A_HOST") ns=storage-b; st=$TAG_B; ac=$TAG_A; n=1; peer=2
    sip=10.10.2.1; rip=10.10.1.1; rid=192.0.2.162; in=STORAGE-B; out=NET2-NONE ;;
  "$B_HOST") ns=storage-a; st=$TAG_A; ac=$TAG_B; n=2; peer=1
    sip=10.10.1.2; rip=10.10.2.2; rid=192.0.2.163; in=NET2-NONE; out=STORAGE-B ;;
  *) echo "Check A_HOST and B_HOST"; exit 1 ;;
esac

vlan() {
  local tag=$1 parent=$2 dev=vlan$1
  sudo ip link set "$parent" up
  if ! ip link show "$dev" >/dev/null 2>&1; then
    sudo ip link add link "$parent" name "$dev" type vlan id "$tag"
  fi
  ip -d -o link show dev "$dev" | grep -F "@$parent:" | grep -Eq "vlan protocol 802[.]1Q id $tag( |$)"
  sudo ip link set "$dev" up
}

vlan "$ac" enp216s0np0
vlan "$TAG_T" enp216s0np0
sudo ip netns list | awk '{print $1}' | grep -Fxq "$ns" || sudo ip netns add "$ns"
if ! sudo ip -n "$ns" link show "vlan$st" >/dev/null 2>&1; then
  vlan "$st" enp134s0f0
  sudo ip link set "vlan$st" netns "$ns"
fi

sudo ip -n "$ns" link set lo up
sudo ip -n "$ns" link set "vlan$st" up
sudo ip -n "$ns" addr replace "$sip/24" dev "vlan$st"
sudo ip addr replace "$rip/24" dev "vlan$ac"
sudo ip addr replace "10.10.3.$n/24" dev "vlan$TAG_T"
sudo ip -6 addr replace "fdcc:23fc:1f15:2506::$n/64" dev "vlan$TAG_T"
if [ "$n" = 2 ]; then
  sudo ip -6 addr replace fdcc:23fc:1f15:2508::2/64 dev "vlan$ac"
fi

if ! sudo grep -qx 'bgpd=yes' /etc/frr/daemons; then
  sudo sed -i 's/^bgpd=.*/bgpd=yes/' /etc/frr/daemons
  sudo systemctl restart frr
else
  sudo systemctl start frr
fi

sudo vtysh <<FRR
configure terminal
ipv6 prefix-list STORAGE-B seq 10 permit fdcc:23fc:1f15:2508::/64
ipv6 prefix-list NET2-NONE seq 10 deny any
router bgp 6500$n
 bgp router-id $rid
 no bgp default ipv4-unicast
 neighbor fdcc:23fc:1f15:2506::$peer remote-as 6500$peer
 address-family ipv6 unicast
  neighbor fdcc:23fc:1f15:2506::$peer activate
  neighbor fdcc:23fc:1f15:2506::$peer prefix-list $in in
  neighbor fdcc:23fc:1f15:2506::$peer prefix-list $out out
 exit-address-family
end
FRR

if [ "$n" = 2 ]; then
  sudo vtysh -c 'configure terminal' -c 'router bgp 65002' \
    -c 'address-family ipv6 unicast' -c 'network fdcc:23fc:1f15:2508::/64'
fi
SH
```

</details>

**pc163.** Check that Storage A can reach Router A.

```bash
sudo ip netns exec storage-a ping -c 3 -W 2 -I "vlan$TAG_A" 10.10.1.1
```

**pc162.** Check transit and BGP. Continue when the peer has one received prefix and the route below uses the transit VLAN.

```bash
ping -6 -c 3 -W 2 -I "vlan$TAG_T" fdcc:23fc:1f15:2506::2
sudo vtysh -c 'show bgp ipv6 unicast summary'
ip -6 route show exact fdcc:23fc:1f15:2508::/64 proto bgp
```

## 2. Install BMv2 and unpack the code

**pc162 only.** Install the P4 compiler, BMv2 and the Python environment. The package block uses the [P4 project’s Ubuntu packages](https://github.com/p4lang/p4c#installing-packaged-versions-of-p4c).

```bash
bash -e <<'SH'
sudo apt-get update
sudo apt-get install -y python3-venv curl ca-certificates

if ! command -v p4c-bm2-ss >/dev/null || ! command -v simple_switch_grpc >/dev/null; then
  base=https://download.opensuse.org/repositories/home:/p4lang/xUbuntu_22.04
  sudo install -d -m 755 /etc/apt/keyrings
  key=$(mktemp); trap 'rm -f "$key"' EXIT
  curl -fsSL "$base/Release.key" -o "$key"
  sudo install -m 644 "$key" /etc/apt/keyrings/p4lang.asc
  echo "deb [signed-by=/etc/apt/keyrings/p4lang.asc] $base/ /" | sudo tee /etc/apt/sources.list.d/home:p4lang.list
  sudo apt-get update
  sudo apt-get install -y p4lang-p4c p4lang-bmv2
fi

cd "$HOME/net2-frr-sense"
python3 -m zipfile -e first_p4_route.zip "$HOME"
cp check_route_live.py "$HOME/first_p4_route/"
python3 -m zipfile -e p4_wire.zip "$HOME/first_p4_route"

cd "$HOME/first_p4_route"
python3 -m venv .venv
.venv/bin/python -m pip install 'p4runtime-shell==0.0.6' 'p4runtime==1.4.1' \
  'protobuf==3.20.3' 'grpcio==1.86.0' 'googleapis-common-protos==1.73.0'
.venv/bin/python -m pip check
SH
```

**pc163 only.** The probes use the system Python.

```bash
mkdir -p "$HOME/p4_wire"
python3 -m zipfile -e "$HOME/net2-frr-sense/p4_wire.zip" "$HOME/p4_wire"
```

**Both hosts, once after unpacking.** The original scripts contain the hostnames, VLAN tags and a link-local address from our reservation. This block adapts the unpacked copies to step 1. It uses Router A’s transit IPv6 address to resolve its MAC. The P4 program and the tested IPv6 prefix stay the same. If you change the mapping later, unpack fresh copies first.

```bash
python3 - <<'PY'
import os, re, socket
from pathlib import Path

a, b = os.environ["A_HOST"], os.environ["B_HOST"]
ta, tb, tt = (int(os.environ[k]) for k in ("TAG_A", "TAG_B", "TAG_T"))
assert len({ta, tb, tt}) == 3 and all(1 <= tag <= 4094 for tag in (ta, tb, tt))
assert a != b and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", h) for h in (a, b))
host = socket.gethostname().split(".")[0]
assert host in (a, b), "Check A_HOST and B_HOST"

folder = Path.home() / ("first_p4_route" if host == a else "p4_wire")
files = (["check_route.py", "check_route_live.py", "wire_router.py"]
         if host == a else ["run_probes.sh", "probe.py"])
mapping = {"pc162": a, "pc163": b, "vlan2504": f"vlan{ta}", "vlan2506": f"vlan{tt}"}
pattern = re.compile(r"\b(?:pc162|pc163|vlan2504|vlan2506)\b")

for name in files:
    path = folder / name
    text = pattern.sub(lambda m: mapping[m.group()], path.read_text())
    if name == "probe.py":
        text = text.replace("0xFFF != 2506:", f"0xFFF != {tt}:")
        text = text.replace("fe80::ba83:3ff:fe7a:e0b8", "fdcc:23fc:1f15:2506::1")
    path.write_text(text)
PY
```

## 3. Verify the P4 table before sending packets

**pc162.** The first script copies one route into BMv2 and reads it back. The second watches a running table. Leave it open.

```bash
cd "$HOME/first_p4_route"
.venv/bin/python -u check_route.py && .venv/bin/python -u check_route_live.py --watch
```

**pc163.** Wait until pc162 prints `PRESENT`, then withdraw the prefix.

```bash
sudo vtysh -c 'configure terminal' -c 'router bgp 65002' \
  -c 'address-family ipv6 unicast' -c 'no network fdcc:23fc:1f15:2508::/64'
```

Wait until pc162 prints `ABSENT`, then restore the prefix on pc163.

```bash
sudo vtysh -c 'configure terminal' -c 'router bgp 65002' \
  -c 'address-family ipv6 unicast' -c 'network fdcc:23fc:1f15:2508::/64'
```

The watcher should print `PRESENT`, then `PASS`, and exit. The last command also restores the advertisement if you interrupt the manual test after withdrawal.

## 4. Verify packets on the network

**Terminal A on pc162.** Start the software P4 router and leave it running.

```bash
cd "$HOME/first_p4_route"
sudo .venv/bin/python -u wire_router.py
```

**Terminal B on pc163.** Start the sender and receiver. This script withdraws and restores the route for you. At each prompt, press Enter once when terminal A shows the requested state.

```bash
cd "$HOME/p4_wire"
sudo bash run_probes.sh
```

| State on pc162 | Router B received | Cumulative P4 counters: ingress / forwarded / misses |
|---|---:|---:|
| Route present | 3 of 3 | 3 / 3 / 0 |
| Route withdrawn | 0 of 3 | 6 / 3 / 3 |
| Route restored | 3 of 3 | 9 / 6 / 3 |

The receiver on Router B’s transit VLAN checks sequences 1–3, both transit MAC addresses and hop limit 63. The destination is Router B’s own `fdcc:23fc:1f15:2508::2`. Capture inside Storage B is a later test.

After the final counters, press **Ctrl+C on pc162**. This stops BMv2 and removes its temporary Linux routing rule. Verify that FRR’s route is present again:

```bash
ip -6 route show exact fdcc:23fc:1f15:2508::/64 proto bgp
```

## Next step

Implement the same IPv6 forwarding logic as an Alveo U280 bitstream. Map the FPGA ports, VLANs and counters, then connect the host watcher to the board’s table API. With one bitstream loaded, repeat the three batches. The hardware test passes when Router B receives **3 / 0 / 3** probes and the FPGA counters finish at **9 ingress, 6 forwarded, 3 misses**.
