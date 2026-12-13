import os

from hypothesis import settings

# Mixed file selections can visit the integration directory more than once.
pytest_plugins = ("tests.integration_fixtures",)

# No deadline: shared CI runners are slow enough to make timing-based failures flaky.
settings.register_profile("default", deadline=None)
settings.register_profile("thorough", deadline=None, max_examples=2000)
settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "default"))
