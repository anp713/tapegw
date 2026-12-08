"""install.sh into a staging tree: layout, wrapper, unit, config handling, updates."""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(root, *extra):
    return subprocess.run([os.path.join(HERE, "install.sh"), "--root", str(root), "--python", sys.executable, *extra],
                          capture_output=True, text=True)


def test_install_layout_and_update(tmp_path):
    root = tmp_path / "r"
    r = run(root)
    assert r.returncode == 0, r.stderr
    opt = root / "opt/tapegw"
    for p in ("tapegw/cli.py", "deploy/build_versitygw.sh", "versitygw-plugin/tapegw.go", "VERSION",
              "install.sh", "uninstall.sh", "licenses/versitygw-LICENSE"):
        assert (opt / p).exists(), p
    if os.path.exists(os.path.join(HERE, "vendor", "versitygw")):    # release archive, not a git checkout
        assert os.access(opt / "libexec/versitygw", os.X_OK) and (opt / "libexec/tapegw.so").exists()
    wrapper = (root / "usr/local/bin/tapegw").read_text()
    assert f"exec {sys.executable} -m tapegw" in wrapper and "PYTHONPATH=/opt/tapegw" in wrapper
    unit = (root / "etc/systemd/system/tapegw.service").read_text()
    assert f"ExecStart={sys.executable} -m tapegw -c /etc/tapegw/tapegw.toml serve" in unit
    assert "RuntimeDirectory=tapegw" in unit and "TimeoutStopSec=3600" in unit
    conf = root / "etc/tapegw/tapegw.toml"
    assert oct(conf.stat().st_mode & 0o777) == "0o600"
    out = subprocess.run([sys.executable, "-m", "tapegw", "--help"], capture_output=True, text=True,
                         env=dict(os.environ, PYTHONPATH=str(opt)), cwd="/")
    assert out.returncode == 0 and "serve" in out.stdout

    conf.write_text('# mine\nversitygw_plugin = "/usr/libexec/tapegw/tapegw.so"\n')
    (opt / "tapegw/stale.py").write_text("old file")
    r = run(root)
    assert r.returncode == 0
    assert conf.read_text().startswith("# mine"), "an update must keep tapegw.toml"
    assert "RPM paths" in r.stderr
    assert not (opt / "tapegw/stale.py").exists(), "an update replaces the program directory"


def test_refuses_old_python(tmp_path):
    fake = tmp_path / "python3.9"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    r = subprocess.run([os.path.join(HERE, "install.sh"), "--root", str(tmp_path / "r"), "--python", str(fake)],
                       capture_output=True, text=True)
    assert r.returncode != 0 and "Python 3.11" in r.stderr
