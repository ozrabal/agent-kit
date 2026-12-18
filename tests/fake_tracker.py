"""The tracker parts every test fake needs (tracker.Tracker's defaults): its own forge, no shipped file, Closes #n."""


class FakeTrackerBase:
    shipped_file = None

    @property
    def forge(self):
        return self

    def pr_ref(self, issue):
        return f"Closes #{issue['number']}"

    def claims(self, n):
        return [dict(c) for c in self.__dict__.setdefault("_claims", {}).get(n, [])]

    def claim(self, n, host, ts, over=None):
        cs = self.__dict__.setdefault("_claims", {}).setdefault(n, [])
        for c in cs:
            if over and c["order"] == over["order"]:
                c["released"] = True
        cs.append({"host": host, "ts": ts, "released": False, "order": len(cs) + 1})

    def release(self, n, host):
        for c in self.__dict__.setdefault("_claims", {}).get(n, []):
            if host is None or c["host"] == host:
                c["released"] = True
