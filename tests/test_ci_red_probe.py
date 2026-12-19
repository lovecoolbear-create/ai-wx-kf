"""临时探针：故意失败，用来确认 CI 红灯。验证后会 revert，不留在分支上。"""


def test_ci_red_probe_intentional_failure():
    assert False, "intentional CI red probe"
