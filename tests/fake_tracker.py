"""The tracker parts every test fake needs (tracker.Tracker's defaults): its own forge, no shipped file, Closes #n."""


class FakeTrackerBase:
    shipped_file = None

    @property
    def forge(self):
        return self

    def pr_ref(self, issue):
        return f"Closes #{issue['number']}"
