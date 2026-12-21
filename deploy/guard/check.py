"""Run only in a disposable network namespace on CI. No VPN or external traffic."""
import os
import socket
import subprocess

from policy import rules

subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
listener = socket.socket()
listener.bind(("127.0.0.1", 0))
listener.listen(16)
listener.settimeout(2)


def connect(uid, allowed):
    # Separate processes create the sockets under the same UIDs as the stack.
    pid = os.fork()
    if not pid:
        os.setuid(uid)
        with socket.socket() as client:
            client.settimeout(2)
            ok = client.connect_ex(listener.getsockname()) == 0
        os._exit(int(ok != allowed))
    assert os.waitpid(pid, 0)[1] == 0, (uid, allowed)
    if allowed:
        listener.accept()[0].close()


for name, users in (("a", [31001, 31002, 31003]), ("b", [1000])):
    for uid in users:
        connect(uid, True)
    policy = rules(name, "172.31.250.11", "1000:1000", "nameserver 10.64.0.1")
    subprocess.run(["nft", "-f", "-"], input=policy, text=True, check=True)
    for uid in users:
        connect(uid, False)
    connect(2000, True)
print("Both exit policies refused loopback for guarded users and preserved control access.")
