import csv, json, sys
src, dst = sys.argv[1], sys.argv[2]
rows = list(csv.DictReader(open(src)))
values = [int(r["signups"]) for r in rows]
json.dump({"days": len(values), "total": sum(values),
           "best": max(values), "mean": round(sum(values) / len(values), 1)},
          open(dst, "w"), indent=2)
