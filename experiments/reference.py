import collections
import json
import subprocess

from artifacts import records


def value(payload, start, end):
    return int.from_bytes(payload[start:end], "big")


class Reference:
    def __init__(self):
        self.orders = {}
        self.stocks = {}
        self.hours = False

    def update(self, raw):
        kind = chr(raw[0])
        locate = value(raw, 1, 3)
        if kind == "S":
            if raw[11:12] in (b"Q", b"M", b"C"):
                self.hours = raw[11:12] == b"Q"
        elif kind == "R":
            self.stocks.setdefault(locate, ["?", False, False, False])
        elif kind == "W":
            for status in self.stocks.values():
                status[3] = True
        elif kind == "H":
            state = self.stocks[locate]
            action = chr(raw[19])
            if self.hours and action == "T" and state[0] in {"H", "P", "Q"}:
                state[1] = True
            state[0] = action
            if action == "T":
                state[3] = False
        elif kind == "h" and raw[19:20] == b"Q":
            self.stocks[locate][2] = raw[20:21] == b"H"
        elif kind == "Q" and raw[-1:] == b"O":
            self.stocks[locate][1] = True
        elif kind in {"A", "F"}:
            key = value(raw, 11, 19)
            if key in self.orders:
                raise ValueError("duplicate order")
            self.orders[key] = [locate, chr(raw[19]), value(raw, 32, 36),
                                value(raw, 20, 24), value(raw, 36, 40)]
        elif kind in {"E", "C", "X", "D", "U"}:
            key = value(raw, 11, 19)
            order = self.orders.get(key)
            if order is None:
                raise ValueError(f"unknown order {key}")
            if order[0] != locate:
                raise ValueError("wrong locate on order update")
            if kind == "D":
                del self.orders[key]
            elif kind == "U":
                new_key = value(raw, 19, 27)
                if new_key in self.orders:
                    raise ValueError("duplicate replacement")
                self.orders[new_key] = [locate, order[1], value(raw, 31, 35),
                                        value(raw, 27, 31), order[4]]
                del self.orders[key]
            else:
                order[3] -= value(raw, 19, 23)
                if order[3] < 0:
                    raise ValueError("negative remaining size")
                if not order[3]:
                    del self.orders[key]

    def state(self, next_sequence):
        orders = sorted([o[0], key, *o[1:]] for key, o in self.orders.items())
        levels = collections.defaultdict(collections.Counter)
        for locate, _, side, price, shares, _ in orders:
            levels[locate, side][price] += shares
        stocks = []
        for locate, state in sorted(self.stocks.items()):
            sides = [sorted([p, q] for p, q in levels[locate, side].items()) for side in "BS"]
            stocks.append([locate, *state, *sides])
        return {"next": next_sequence, "hours": self.hours, "orders": orders, "stocks": stocks}


def verify(core, path, prefix, stride, dense_start=1):
    reference = Reference()
    checkpoints = sequence = last = 0
    with subprocess.Popen([core, "checkpoints", path, str(prefix), str(stride), str(dense_start)],
                          stdout=subprocess.PIPE, text=True) as native:
        def compare():
            nonlocal checkpoints, last
            line = native.stdout.readline()
            if not line or json.loads(line) != reference.state(sequence + 1):
                raise ValueError(f"book disagreement at sequence {sequence}, file ordinal {ordinal}")
            checkpoints += 1
            last = sequence

        try:
            for sequence, (ordinal, raw) in enumerate(records(path), 1):
                try:
                    reference.update(raw)
                except (ValueError, KeyError) as exc:
                    raise ValueError(f"reference book at sequence {sequence}, file ordinal {ordinal}: {exc}") from exc
                if dense_start <= sequence < dense_start + prefix or (stride and sequence % stride == 0):
                    compare()
            if last != sequence:
                compare()
            if native.stdout.readline() or native.wait():
                raise ValueError("unexpected native checkpoint output or failure")
        finally:
            if native.poll() is None:
                native.kill()
    return {"records": sequence, "matched_checkpoints": checkpoints,
            "dense_count": prefix, "dense_start": dense_start, "checkpoint_stride": stride}
