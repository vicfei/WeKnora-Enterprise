#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# 策略发展部 7 KB 使用统计·2026年11月整月（2026-11-01 ~ 2026-12-01，严格不含12月）
# 层级：知识库汇总行 + 各UM明细行；列=调阅数,检索数,问答数,会话数,问题数,最后一次提问时间
# 口径：调阅/检索=WeKnora-app 日志路径（11月窗口；日志无用户号，UM行留"-"）
#       问答数=答案引用该库次数(DB)；会话数=去重会话；问题数=引用前最近一条提问的配对次数；最后提问时间=该口径最晚值
import csv, io, os, subprocess, sys
from collections import defaultdict

KB_IDS = ["5379ed32-4ee7-4755-a892-b0bf56c41a76","a79fa192-803e-423e-a7ce-3761e21443d8",
          "d0d527ce-5372-460a-b9f2-5765ac47c7cc","9242b766-59d7-4853-a948-7c1b8d415252",
          "15147326-2f7e-4437-8d51-ae971db49eba","232a956c-24ef-4d6f-b65e-fb6414effd93",
          "f97a76ea-4344-4368-b08d-ca8f397c7456"]
IN = ",".join("'%s'" % i for i in KB_IDS)
OUT = "/tmp/kb-usage-cl7/kb-usage-202611.csv"
NOV_S, NOV_E = "2026-11-01", "2026-12-01"

def denv(n):
    r = subprocess.run(["docker","exec","WeKnora-app","printenv",n], stdout=subprocess.PIPE)
    return r.stdout.decode().strip()

def psql_rows(sql):
    cmd = ["docker","exec","-e","PGPASSWORD="+denv("DB_PASSWORD"),"-e","PGOPTIONS=-c statement_timeout=600000","WeKnora-postgres","psql",
           "-h",denv("DB_HOST"),"-p",denv("DB_PORT"),"-U",denv("DB_USER"),"-d",denv("DB_NAME"),
           "--csv","-c",sql]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:
        sys.stderr.write(r.stderr.decode()); raise SystemExit("psql 失败")
    return list(csv.DictReader(io.StringIO(r.stdout.decode("utf-8","replace"))))

SQL_AGG = ("SELECT kb.name AS kb, kb.id AS kbid, "
  "coalesce(nullif(u.email,''), regexp_replace(s.user_id,'^api_external_user:[0-9]+:','')) AS um, "
  "count(*) AS refs, "
  "count(q.content) FILTER (WHERE q.content IS NOT NULL AND btrim(q.content)<>'') AS qcnt, "
  "max(q.created_at) FILTER (WHERE q.content IS NOT NULL AND btrim(q.content)<>'') AS last_q "
  "FROM knowledge_bases kb "
  "JOIN messages m ON m.deleted_at IS NULL AND m.created_at >= '%s' AND m.created_at < '%s' "
  "AND m.knowledge_references::text LIKE '%%'||kb.id||'%%' "
  "JOIN sessions s ON s.id=m.session_id "
  "LEFT JOIN users u ON u.id=s.user_id "
  "LEFT JOIN LATERAL (SELECT c.content, c.created_at FROM messages c WHERE c.session_id=m.session_id "
  "AND c.role='user' AND c.created_at<=m.created_at AND c.deleted_at IS NULL "
  "ORDER BY c.created_at DESC LIMIT 1) q ON true "
  "WHERE kb.id IN (%s) GROUP BY 1, 2, 3") % (NOV_S, NOV_E, IN)

SQL_SESS = ("SELECT kb.name AS kb, kb.id AS kbid, "
  "coalesce(nullif(u.email,''), regexp_replace(s.user_id,'^api_external_user:[0-9]+:','')) AS um, "
  "m.session_id AS sid FROM knowledge_bases kb "
  "JOIN messages m ON m.deleted_at IS NULL AND m.created_at >= '%s' AND m.created_at < '%s' "
  "AND m.knowledge_references::text LIKE '%%'||kb.id||'%%' "
  "JOIN sessions s ON s.id=m.session_id "
  "LEFT JOIN users u ON u.id=s.user_id WHERE kb.id IN (%s)") % (NOV_S, NOV_E, IN)

LOGPIPE = ("docker logs WeKnora-app --since %sT00:00:00 --until %sT00:00:00 2>&1 "
  "| grep -oE 'knowledge-bases/[0-9a-f-]{36}/[a-z-]+(/[a-z-]+)?' "
  "| grep -E '%s' | sort | uniq -c") % (NOV_S, NOV_E, "|".join(k[:8] for k in KB_IDS))

def main():
    rows = psql_rows(SQL_AGG)
    kb_agg = {}
    for r in rows:
        key = (r["kb"], r["kbid"])
        kb = kb_agg.setdefault(key, {"refs":0,"q":0,"last":"","ums":{}})
        um = kb["ums"].setdefault(r["um"], {"refs":0,"q":0,"last":""})
        n, q = int(r["refs"]), int(r["qcnt"] or 0)
        kb["refs"] += n; um["refs"] += n
        kb["q"] += q;   um["q"] += q
        if r["last_q"]:
            kb["last"] = max(kb["last"], r["last_q"])
            um["last"] = max(um["last"], r["last_q"])
    sess = defaultdict(set)
    for r in psql_rows(SQL_SESS):
        sess[(r["kb"], r["kbid"], r["um"])].add(r["sid"])
    browse, search = defaultdict(int), defaultdict(int)
    lg = subprocess.run(["bash","-c",LOGPIPE], stdout=subprocess.PIPE).stdout.decode("utf-8","replace")
    for line in lg.splitlines():
        parts = line.split()
        if len(parts) != 2: continue
        n, path = int(parts[0]), parts[1]
        seg = path.split("/")[1:]
        kbid = seg[0]
        if len(seg) >= 3 and seg[1] == "knowledge" and seg[2] == "search":
            search[kbid] += n
        else:
            browse[kbid] += n
    out = [["知识库","用户UM","调阅数","检索数","问答数","会话数","问题数","最后一次提问时间"]]
    for (name, kbid), kb in sorted(kb_agg.items(), key=lambda x: -x[1]["refs"]):
        kbsids = set()
        for (n, k, u), s in sess.items():
            if (n, k) == (name, kbid): kbsids |= s
        out.append([name, "(汇总)", str(browse.get(kbid,0)), str(search.get(kbid,0)),
                    str(kb["refs"]), str(len(kbsids)), str(kb["q"]), (kb["last"] or "")[:16]])
        for um, umr in sorted(kb["ums"].items(), key=lambda x: -x[1]["refs"]):
            out.append(["", um, "-", "-", str(umr["refs"]),
                        str(len(sess.get((name, kbid, um), ()))),
                        str(umr["q"]), (umr["last"] or "")[:16]])
    os.makedirs("/tmp/kb-usage-cl7", exist_ok=True)
    with open(OUT, "w", newline="") as f:
        csv.writer(f).writerows(out)
    print("\n".join(",".join(r) for r in out))
    print("\n# CSV 已写入 %s（UTF-8，%d 行）" % (OUT, len(out)))

if __name__ == "__main__":
    main()
