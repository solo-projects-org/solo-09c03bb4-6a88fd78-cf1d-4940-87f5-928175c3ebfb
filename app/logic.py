"""核心业务逻辑：CSV 解析、换表、隔离分类、合格摘录查询、单期支持上限。"""
import csv
import io
from datetime import datetime

# 清单字段（标准名 -> 可接受的中文/英文表头）
LIST_FIELDS = {
    "ref": ("编号", "ref", "id", "题号", "摘录编号"),
    "issue": ("报期", "issue", "newspaper_issue"),
    "edition": ("影印版", "edition", "facsimile"),
    "page_start": ("起始页", "起止页起", "start_page", "page_start", "from"),
    "page_end": ("终止页", "起止页止", "end_page", "page_end", "to"),
}

# 对照表字段
MAPPING_FIELDS = {
    "issue": ("报期", "issue", "newspaper_issue"),
    "edition": ("影印版", "edition", "facsimile"),
    "facs_page": ("影印页", "facsimile_page", "facs_page", "facs"),
    "base_page": ("底本页", "馆藏底本页", "base_page", "base"),
}


class UploadError(Exception):
    """上传内容不合法（表头缺失、行错误、空文件等）。"""


def decode_bytes(raw):
    """优先 UTF-8（含 BOM），失败再尝试 GBK。"""
    if raw is None:
        return ""
    for enc in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _build_header_map(fieldnames, spec):
    """把实际表头映射到标准字段名，返回 {标准名: 实际列名}。"""
    if not fieldnames:
        raise UploadError("CSV 缺少表头行")
    normalized = {(c or "").strip(): c for c in fieldnames}
    header_map = {}
    missing = []
    for std, aliases in spec.items():
        found = None
        for alias in aliases:
            if alias in normalized:
                found = normalized[alias]
                break
        if found is None:
            missing.append(spec[std][0])
        else:
            header_map[std] = found
    if missing:
        raise UploadError("CSV 缺少必需列：%s" % "、".join(missing))
    return header_map


def _parse_page(value, line_no, label):
    text = (value or "").strip()
    if not text:
        raise UploadError("第 %d 行%s为空" % (line_no, label))
    try:
        num = int(text)
    except ValueError:
        raise UploadError("第 %d 行%s不是整数：%r" % (line_no, label, text))
    if num <= 0:
        raise UploadError("第 %d 行%s必须为正整数：%r" % (line_no, label, text))
    return num


def parse_list_csv(raw):
    """解析训练摘录 / 评测引文清单。

    返回 list[dict(ref, issue, edition, page_start, page_end)]。
    """
    text = decode_bytes(raw)
    reader = csv.DictReader(io.StringIO(text))
    header_map = _build_header_map(reader.fieldnames, LIST_FIELDS)
    rows = []
    seen = set()
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if v):
            continue  # 跳过空行
        ref = (row.get(header_map["ref"]) or "").strip()
        issue = (row.get(header_map["issue"]) or "").strip()
        edition = (row.get(header_map["edition"]) or "").strip()
        if not ref:
            raise UploadError("第 %d 行编号为空" % line_no)
        if not issue:
            raise UploadError("第 %d 行报期为空（编号 %s）" % (line_no, ref))
        if not edition:
            raise UploadError("第 %d 行影印版为空（编号 %s）" % (line_no, ref))
        page_start = _parse_page(row.get(header_map["page_start"]), line_no, "起始页")
        page_end = _parse_page(row.get(header_map["page_end"]), line_no, "终止页")
        if page_start > page_end:
            raise UploadError(
                "第 %d 行起始页 %d 大于终止页 %d（编号 %s）"
                % (line_no, page_start, page_end, ref)
            )
        key = (ref, issue, edition)
        if key in seen:
            raise UploadError("第 %d 行编号重复：%s（同报期同影印版）" % (line_no, ref))
        seen.add(key)
        rows.append(
            dict(
                ref=ref,
                issue=issue,
                edition=edition,
                page_start=page_start,
                page_end=page_end,
            )
        )
    if not rows:
        raise UploadError("CSV 没有任何数据行")
    return rows


def parse_mapping_csv(raw):
    """解析页码对照表。

    返回 list[dict(issue, edition, facs_page, base_page)]。
    """
    text = decode_bytes(raw)
    reader = csv.DictReader(io.StringIO(text))
    header_map = _build_header_map(reader.fieldnames, MAPPING_FIELDS)
    rows = []
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if v):
            continue
        issue = (row.get(header_map["issue"]) or "").strip()
        edition = (row.get(header_map["edition"]) or "").strip()
        if not issue:
            raise UploadError("第 %d 行报期为空" % line_no)
        if not edition:
            raise UploadError("第 %d 行影印版为空" % line_no)
        facs_page = _parse_page(row.get(header_map["facs_page"]), line_no, "影印页")
        base_page = _parse_page(row.get(header_map["base_page"]), line_no, "底本页")
        # 注意：文件内允许同一影印页重复出现，是否冲突（同页对应不同底本页）
        # 由 swap_mapping 在事务内统一判定，冲突时整表退回。
        rows.append(
            dict(
                issue=issue,
                edition=edition,
                facs_page=facs_page,
                base_page=base_page,
            )
        )
    if not rows:
        raise UploadError("对照表没有任何数据行")
    return rows


def replace_entries(conn, kind, rows):
    """整表替换训练摘录或评测引文（在调用方事务内执行）。"""
    if kind not in ("training", "eval"):
        raise ValueError("kind must be training or eval")
    conn.execute("DELETE FROM entries WHERE kind = ?", (kind,))
    conn.executemany(
        """
        INSERT INTO entries (ref, kind, issue, edition, page_start, page_end)
        VALUES (:ref, :kind, :issue, :edition, :page_start, :page_end)
        """,
        [dict(kind=kind, **r) for r in rows],
    )


def swap_mapping(conn, rows, note=""):
    """整表更换页码对照。

    - 同一 (报期, 影印版, 影印页) 对应多个不同底本页 -> 整表退回，
      记录为 rejected 版本，当前生效版本保持不变。
    - 成功 -> 新写入一个 active 版本并返回 (version_id, None)。
    - 冲突 -> 返回 (None, reject_reason)。
    """
    # 冲突检测：同影印页 -> 不同底本页
    facs_to_bases = {}
    for r in rows:
        key = (r["issue"], r["edition"], r["facs_page"])
        facs_to_bases.setdefault(key, set()).add(r["base_page"])
    conflicts = {k: sorted(v) for k, v in facs_to_bases.items() if len(v) > 1}
    # with conn: 在已有事务中为保存点，在自动提交模式下开启新事务，两种调用都兼容。
    with conn:
        if conflicts:
            reason_parts = [
                "%s / %s 影印第 %d 页同时对应底本第 %s 页"
                % (issue, edition, facs, "、".join(str(p) for p in bases))
                for (issue, edition, facs), bases in sorted(conflicts.items())
            ]
            reason = "；".join(reason_parts)
            cur = conn.execute(
                """
                INSERT INTO mapping_versions (created_at, status, note, reject_reason)
                VALUES (?, 'rejected', ?, ?)
                """,
                (datetime.now().isoformat(timespec="seconds"), note, reason),
            )
            rejected_id = cur.lastrowid
            conn.executemany(
                """
                INSERT INTO mapping_entries (version_id, issue, edition, facs_page, base_page)
                VALUES (:version_id, :issue, :edition, :facs_page, :base_page)
                """,
                [dict(version_id=rejected_id, **r) for r in rows],
            )
            return None, reason

        cur = conn.execute(
            """
            INSERT INTO mapping_versions (created_at, status, note, reject_reason)
            VALUES (?, 'active', ?, '')
            """,
            (datetime.now().isoformat(timespec="seconds"), note),
        )
        version_id = cur.lastrowid
        conn.executemany(
            """
            INSERT INTO mapping_entries (version_id, issue, edition, facs_page, base_page)
            VALUES (:version_id, :issue, :edition, :facs_page, :base_page)
            """,
            [dict(version_id=version_id, **r) for r in rows],
        )
    return version_id, None


def get_active_version_id(conn):
    row = conn.execute(
        "SELECT id FROM mapping_versions WHERE status = 'active' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["id"] if row else None


def _page_range(start, end):
    return range(start, end + 1)


def classify(conn, version_id):
    """按指定对照版本计算所有训练摘录的处置结果。

    返回 dict:
      issues:   {issue: {'status': 'active'|'paused', 'reason': str}}
      training: list[dict(entry 行 + status + eval_refs + missing_pages)]
      eval:     list[dict(entry 行 + missing_pages)]
    状态：quarantined（隔离）/ pending（待核）/ qualified（合格）/
          paused（该期暂停供数）
    """
    entries = conn.execute(
        "SELECT * FROM entries ORDER BY kind DESC, issue, ref"
    ).fetchall()
    mapping_rows = conn.execute(
        "SELECT issue, edition, facs_page, base_page FROM mapping_entries "
        "WHERE version_id = ?",
        (version_id,),
    ).fetchall() if version_id else []

    # (issue, edition, facs_page) -> base_page
    facs_lookup = {
        (r["issue"], r["edition"], r["facs_page"]): r["base_page"] for r in mapping_rows
    }

    def base_pages_for(entry):
        """返回 (底本页集合, 缺对照的影印页列表)。"""
        bases, missing = set(), []
        for p in _page_range(entry["page_start"], entry["page_end"]):
            base = facs_lookup.get((entry["issue"], entry["edition"], p))
            if base is None:
                missing.append(p)
            else:
                bases.add(base)
        return bases, missing

    eval_rows = [e for e in entries if e["kind"] == "eval"]
    training_rows = [e for e in entries if e["kind"] == "training"]

    # 每期评测引文的底本页并集与缺页情况
    issue_eval_bases, issue_eval_missing = {}, {}
    issue_eval_detail = {}
    for e in eval_rows:
        bases, missing = base_pages_for(e)
        issue_eval_bases.setdefault(e["issue"], set()).update(bases)
        issue_eval_missing.setdefault(e["issue"], set()).update(missing)
        issue_eval_detail.setdefault(e["issue"], []).append(dict(e, missing_pages=missing))

    issues = {}
    all_issues = sorted({e["issue"] for e in entries})
    for issue in all_issues:
        missing = sorted(issue_eval_missing.get(issue, set()))
        if missing:
            issues[issue] = dict(
                status="paused",
                reason="评测引文 %s 缺对照影印页：%s"
                % (
                    "、".join(d["ref"] for d in issue_eval_detail.get(issue, [])
                              if d["missing_pages"]),
                    "、".join(str(p) for p in missing),
                ),
            )
        else:
            issues[issue] = dict(status="active", reason="")

    eval_out = []
    for e in eval_rows:
        _, missing = base_pages_for(e)
        eval_out.append(dict(e, missing_pages=missing))

    training_out = []
    for t in training_rows:
        issue_status = issues.get(t["issue"], dict(status="active"))["status"]
        bases, missing = base_pages_for(t)
        shared = []
        if not missing:
            eval_set = issue_eval_bases.get(t["issue"], set())
            if bases & eval_set:
                shared = sorted(
                    e["ref"]
                    for e in eval_rows
                    if e["issue"] == t["issue"]
                    and base_pages_for(e)[0] & bases
                )
        if issue_status == "paused":
            status = "paused"
        elif missing:
            status = "pending"
        elif shared:
            status = "quarantined"
        else:
            status = "qualified"
        training_out.append(
            dict(
                t,
                status=status,
                eval_refs=shared,
                missing_pages=missing,
                base_pages=sorted(bases),
            )
        )

    return dict(issues=issues, training=training_out, eval=eval_out)


def qualified_refs(conn, version_id):
    """供下载：仅合格摘录（暂停期不供数，缺对照待核、共用底本页隔离均排除）。

    返回 list[sqlite3.Row]，在调用处立即物化为列表，保证整次下载固定在同一版。
    """
    result = classify(conn, version_id)
    return [t for t in result["training"] if t["status"] == "qualified"]


# ---------------------------------------------------------------------------
# 单期评测支持上限
# ---------------------------------------------------------------------------

def _page_key(p):
    """底本页排序键：已知页在前按数值，缺页假设标识（影印版·页）在后。"""
    if isinstance(p, str):
        return (1, p)
    return (0, p)


def _max_matching(left, edges):
    """二分图最大匹配（Kuhn 增广路）。

    left 为可哈希的左侧节点集合（题号），edges 为邻接 dict：
    左侧节点 -> 可用的右侧节点集合（底本页标识）。返回 (匹配数, 匹配)
    匹配为 dict：左侧节点 -> 右侧节点。
    """
    adj = {u: sorted(edges.get(u, ()), key=_page_key) for u in left}  # 排序保证可复现
    match_right = {}  # right -> left

    def augment(u, seen):
        for v in adj[u]:
            if v in seen:
                continue
            seen.add(v)
            prev = match_right.get(v)
            if prev is None or augment(prev, seen):
                match_right[v] = u
                return True
        return False

    for u in sorted(left):
        augment(u, set())

    matched_left = {u: v for v, u in match_right.items()}
    return len(matched_left), matched_left


def _hall_violator(left, edges, match):
    """从最大匹配未配到页的题出发，沿“题 -> 可用页 -> 该页当前配到的题”
    的交替路收集可达节点（最大匹配上不存在增广路，所以搜索必然停止）。
    返回 (题集合, 页集合)，其中 |页| < |题|，是一组 Hall 反例，可直接
    作为“上界低于题数”时的题号与全部可用页清单。

    match 为 _max_matching 返回值中的“题号 -> 页”映射。
    """
    matched_refs = set(match)
    match_right = {v: u for u, v in match.items()}  # 页 -> 题
    seen_left, seen_right = set(), set()
    stack = [u for u in sorted(left) if u not in matched_refs]
    while stack:
        u = stack.pop()
        if u in seen_left:
            continue
        seen_left.add(u)
        for v in sorted(edges.get(u, ()), key=_page_key):
            if v in seen_right:
                continue
            seen_right.add(v)
            back = match_right.get(v)
            if back is not None:
                stack.append(back)
    return seen_left, seen_right


def issue_support_bound(conn, issue, version_id):
    """计算某报期“最多有多少题能各凭一张不同的底本页作证”。

    一题若有多个版本/引文，同题号合并，任一引用页都可用；每张底本页最多
    支持一题——即在同一报期“题号—底本页”二分图上求最大匹配。

    仅凭已知页：只用当前生效对照表能查到的底本页。一题引用多张影印页时，
    其可用底本页是这些页的底本页集合（同一底本页去重）。

    补齐对照上界：假定每个缺对照的影印页都指向一张与所有其他页（含其他
    缺页）都不相同的新底本页。同一报期、同一影印版的同一缺对照页被多题
    引用时仍只算同一张新底本页；不同影印版同一页号算不同影印页。

    返回 dict:
      issue, version_id,
      eval_refs:   该期题号（评测引文编号去重，按首次出现顺序）
      known_edges: {题号: 可用已知底本页列表}
      known_match: 仅凭已知页最大匹配（题号 -> 底本页）
      known_max:   仅凭已知页最多支持题数
      bound:       补齐对照后的上界
      bound_match: 上界匹配（题号 -> 底本页或 '影印版·影印页' 新页标识）
      gap:         上界匹配中未配到页的题号
      missing:     {题号: 缺对照影印页标识列表}
      witnesses:   {题号: 全部可用页}（已知底本页 + 缺页假设的新底本页）
      limitation:  上界低于题数时为 {refs, pages, num_refs, num_pages}，
                   给出 Hall 反例的一组题号及其全部可用页；否则为 None。
    """
    rows = conn.execute(
        "SELECT * FROM entries WHERE kind = 'eval' AND issue = ? ORDER BY id",
        (issue,),
    ).fetchall()
    if not rows:
        raise ValueError("该报期没有评测引文")

    mapping_rows = conn.execute(
        "SELECT edition, facs_page, base_page FROM mapping_entries "
        "WHERE version_id = ? AND issue = ?",
        (version_id, issue),
    ).fetchall() if version_id else []
    facs_lookup = {(r["edition"], r["facs_page"]): r["base_page"] for r in mapping_rows}

    eval_refs = list(dict.fromkeys(r["ref"] for r in rows))
    known_edges = {ref: set() for ref in eval_refs}
    missing_by_ref = {}
    for r in rows:
        for p in _page_range(r["page_start"], r["page_end"]):
            base = facs_lookup.get((r["edition"], p))
            if base is None:
                missing_by_ref.setdefault(r["ref"], set()).add((r["edition"], p))
            else:
                known_edges[r["ref"]].add(base)

    known_max, known_match = _max_matching(eval_refs, known_edges)

    # 补齐对照上界：每个缺对照影印页假设对应一张全新底本页；同一
    # (影印版, 影印页) 被多题引用时仍只算一页。多缺页题可任取其一，
    # 最大匹配自动为每道能配到的题选一张。
    bound_edges = {}
    for ref in eval_refs:
        extra = {("%s·%d" % (edition, page)) for edition, page in sorted(
            missing_by_ref.get(ref, set()))}
        bound_edges[ref] = known_edges[ref] | extra
    bound_max, bound_match = _max_matching(eval_refs, bound_edges)
    gap = [ref for ref in eval_refs if ref not in bound_match]

    # 题—页清单：每题全部可用页（已知底本页，加上缺对照页假设的新底本页）。
    witnesses = {
        ref: sorted(known_edges[ref])
        + [("%s·%d" % (e, p)) for e, p in sorted(missing_by_ref.get(ref, set()))]
        for ref in eval_refs
    }
    # 上界低于题数时：“给出一组题号和这些题能用的全部页，页数须少于题数”。
    # 上界算法有题未配到页，从这些题出发沿交替路求一个 Hall 反例集合：
    # 该组题的可用页并集必定少于组内题数。
    limitation = None
    if bound_max < len(eval_refs):
        group, _ = _hall_violator(eval_refs, bound_edges, bound_match)
        if group:
            group_pages = set()
            for ref in group:
                group_pages.update(witnesses[ref])
            limitation = dict(
                refs=sorted(group),
                pages=sorted(group_pages, key=_page_key),
                num_refs=len(group),
                num_pages=len(group_pages),
            )

    return dict(
        issue=issue,
        version_id=version_id,
        eval_refs=eval_refs,
        known_edges={ref: sorted(known_edges[ref]) for ref in eval_refs},
        known_match=known_match,
        known_max=known_max,
        bound=bound_max,
        bound_match=bound_match,
        gap=gap,
        missing={ref: sorted("%s·%d" % (e, p) for e, p in missing_by_ref.get(ref, set())) for ref in eval_refs},
        witnesses=witnesses,
        limitation=limitation,
    )
