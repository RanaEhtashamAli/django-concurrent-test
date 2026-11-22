"""Minimal URLconf for the test suite.

Django needs ROOT_URLCONF as soon as a test issues a request through the test
client (the DRF integration tests do).  No routes are required: those tests
assert on 404 responses and middleware behaviour, not on real endpoints.
"""

urlpatterns = []
