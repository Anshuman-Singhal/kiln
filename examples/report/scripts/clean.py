import sys
src, dst = sys.argv[1], sys.argv[2]
lines = [l.strip() for l in open(src) if l.strip() and not l.startswith("#")]
open(dst, "w").write("\n".join(lines) + "\n")
