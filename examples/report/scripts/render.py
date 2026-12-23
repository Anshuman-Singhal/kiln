import json, sys
# argv: cleaned.csv stats.json render.py report.md  (inputs sorted, then output)
stats = json.load(open(sys.argv[2]))
out = sys.argv[-1]
open(out, "w").write(
    f"# Signup report\n\n{stats['total']} signups over {stats['days']} days "
    f"(mean {stats['mean']}/day, best day {stats['best']}).\n")
