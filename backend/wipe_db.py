import os, glob
db = "/home/alexander/src/llama-token-monitor/data/monitor.db"
for f in [db, db + "-wal", db + "-shm"]:
    if os.path.exists(f):
        os.remove(f)
        print("removed", f)
print("done")
