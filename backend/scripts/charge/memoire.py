"""Relève la mémoire (RSS) du serveur 8012 et de ses enfants toutes les 0,5 s.

Usage : python memoire.py <fichier_sortie> — s'arrête avec Ctrl+C ou quand le serveur meurt.
Écrit le pic et indique si le processus a disparu (= serveur tombé).
"""
import sys
import time

import psutil

PORT = 8012


def pid_serveur():
    for c in psutil.net_connections("tcp"):
        if c.laddr and c.laddr.port == PORT and c.status == psutil.CONN_LISTEN:
            return c.pid
    return None


pid = pid_serveur()
if not pid:
    sys.exit("aucun serveur sur 8012")
p = psutil.Process(pid)
pic, t0, mort = 0, time.time(), False
with open(sys.argv[1], "w", encoding="utf-8") as f:
    try:
        while True:
            try:
                total = p.memory_info().rss
                for e in p.children(recursive=True):
                    try:
                        total += e.memory_info().rss
                    except psutil.Error:
                        pass
            except psutil.NoSuchProcess:
                mort = True
                break
            mo = total / 2**20
            pic = max(pic, mo)
            f.write(f"{time.time()-t0:.1f};{mo:.0f}\n")
            f.flush()
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    f.write(f"PIC;{pic:.0f};MORT;{mort}\n")
print(f"pic {pic:.0f} Mo, serveur {'TOMBÉ' if mort else 'vivant'}")
