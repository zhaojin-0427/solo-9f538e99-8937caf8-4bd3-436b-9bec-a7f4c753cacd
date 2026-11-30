"""业务逻辑：登记、试算、开单、退捐、额度释放。

核心不变量：
1. 赞助方可用额度 = 登记额度 - 未释放的出单单据占用的额度。
2. 试算只纳入「未开单且未退捐」的捐款，快照全场结果并带 state_version；
   快照按内容去重，同一 state_version 的多个试算号共享一份逐笔明细。
3. 开单只认与当前 state_version 一致的试算，且只针对该试算中列出的一笔捐款；
   单据上的各家金额从试算快照复制、锁定，开单不重算全场。
4. 待配捐款或可用额度变动都会 bump state_version，旧试算随即失效。
5. 同笔捐款重复开单返回原单（幂等），不消耗额度、不重复锁定。
6. 退捐只影响后续试算/开单，已开单据保留可查。
7. 只有登记「某家已全数收回该单款项」才释放该家在该单上的额度；
   同一家在同一单上重复登记不重复释放。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .allocator import AllocationResult, DonationInput, SponsorInput, allocate
from .db import Database, bump_state_version, get_state_version, snapshot_id_for


class ApiError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class MatchingService:
    def __init__(self, db: Database):
        self.db = db

    # ---------- 查询辅助 ----------

    def _sponsor_rows(self, conn: sqlite3.Connection) -> List[sqlite3.Row]:
        return conn.execute("SELECT * FROM sponsors ORDER BY id").fetchall()

    def _sponsor_projects(self, conn: sqlite3.Connection) -> Dict[int, set]:
        projects: Dict[int, set] = {}
        for row in conn.execute("SELECT sponsor_id, project FROM sponsor_projects"):
            projects.setdefault(row["sponsor_id"], set()).add(row["project"])
        return projects

    def _committed_by_sponsor(self, conn: sqlite3.Connection) -> Dict[int, int]:
        rows = conn.execute(
            "SELECT sponsor_id, COALESCE(SUM(amount_cents), 0) AS total "
            "FROM voucher_lines WHERE released_at IS NULL GROUP BY sponsor_id"
        ).fetchall()
        return {r["sponsor_id"]: r["total"] for r in rows}

    def _released_by_sponsor(self, conn: sqlite3.Connection) -> Dict[int, int]:
        rows = conn.execute(
            "SELECT sponsor_id, COALESCE(SUM(amount_cents), 0) AS total "
            "FROM voucher_lines WHERE released_at IS NOT NULL GROUP BY sponsor_id"
        ).fetchall()
        return {r["sponsor_id"]: r["total"] for r in rows}

    def _sponsor_available(
        self, conn: sqlite3.Connection, sponsor_id: int
    ) -> int:
        row = conn.execute(
            "SELECT quota_cents FROM sponsors WHERE id = ?", (sponsor_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "赞助方不存在")
        committed = self._committed_by_sponsor(conn).get(sponsor_id, 0)
        return row["quota_cents"] - committed

    def _sponsor_out(self, conn: sqlite3.Connection, sponsor: sqlite3.Row):
        committed = self._committed_by_sponsor(conn).get(sponsor["id"], 0)
        released = self._released_by_sponsor(conn).get(sponsor["id"], 0)
        projects = self._sponsor_projects(conn).get(sponsor["id"], set())
        return {
            "id": sponsor["id"],
            "name": sponsor["name"],
            "quota_cents": sponsor["quota_cents"],
            "available_cents": sponsor["quota_cents"] - committed,
            "committed_cents": committed,
            "released_cents": released,
            "projects": sorted(projects),
            "created_at": sponsor["created_at"],
        }

    # ---------- 登记 ----------

    def create_sponsor(
        self, name: str, quota_cents: int, projects: List[str]
    ) -> dict:
        now = _now()
        with self.db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO sponsors(name, quota_cents, created_at) VALUES (?, ?, ?)",
                (name, quota_cents, now),
            )
            sponsor_id = int(cur.lastrowid)
            for project in projects:
                conn.execute(
                    "INSERT INTO sponsor_projects(sponsor_id, project) VALUES (?, ?)",
                    (sponsor_id, project),
                )
            # 新赞助额度入库后，旧试算的可用额度前提已变，作废。
            bump_state_version(conn)
            sponsor = conn.execute(
                "SELECT * FROM sponsors WHERE id = ?", (sponsor_id,)
            ).fetchone()
            return self._sponsor_out(conn, sponsor)

    def list_sponsors(self) -> List[dict]:
        with self.db.tx() as conn:
            return [self._sponsor_out(conn, r) for r in self._sponsor_rows(conn)]

    def get_sponsor(self, sponsor_id: int) -> dict:
        with self.db.tx() as conn:
            sponsor = conn.execute(
                "SELECT * FROM sponsors WHERE id = ?", (sponsor_id,)
            ).fetchone()
            if sponsor is None:
                raise ApiError(404, "赞助方不存在")
            return self._sponsor_out(conn, sponsor)

    def create_donation(self, donor_name: str, project: str, amount_cents: int) -> dict:
        now = _now()
        with self.db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO donations(donor_name, project, amount_cents, created_at) "
                "VALUES (?, ?, ?, ?)",
                (donor_name, project, amount_cents, now),
            )
            donation_id = int(cur.lastrowid)
            bump_state_version(conn)
            return self._donation_out(conn, donation_id)

    def _donation_out(self, conn: sqlite3.Connection, donation_id: int) -> dict:
        row = conn.execute(
            "SELECT * FROM donations WHERE id = ?", (donation_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "捐款不存在")
        voucher = conn.execute(
            "SELECT id FROM vouchers WHERE donation_id = ?", (donation_id,)
        ).fetchone()
        if row["refunded_at"] is not None:
            status = "已退捐"
        elif voucher is not None:
            status = "已开单"
        else:
            status = "待配捐"
        return {
            "id": row["id"],
            "donor_name": row["donor_name"],
            "project": row["project"],
            "amount_cents": row["amount_cents"],
            "created_at": row["created_at"],
            "status": status,
            "refunded_at": row["refunded_at"],
            "refund_reason": row["refund_reason"],
            "voucher_id": voucher["id"] if voucher else None,
        }

    def list_donations(self) -> List[dict]:
        with self.db.tx() as conn:
            ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM donations ORDER BY id"
                ).fetchall()
            ]
            return [self._donation_out(conn, i) for i in ids]

    def get_donation(self, donation_id: int) -> dict:
        with self.db.tx() as conn:
            return self._donation_out(conn, donation_id)

    # ---------- 试算 ----------

    def _pending_donation_rows(
        self, conn: sqlite3.Connection
    ) -> List[sqlite3.Row]:
        return conn.execute(
            "SELECT d.* FROM donations d "
            "LEFT JOIN vouchers v ON v.donation_id = d.id "
            "WHERE d.refunded_at IS NULL AND v.id IS NULL "
            "ORDER BY d.id"
        ).fetchall()

    def _run_trial(
        self, conn: sqlite3.Connection
    ) -> Tuple[AllocationResult, List[sqlite3.Row], List[sqlite3.Row]]:
        sponsors = self._sponsor_rows(conn)
        projects = self._sponsor_projects(conn)
        pending = self._pending_donation_rows(conn)
        committed = self._committed_by_sponsor(conn)

        sponsor_inputs = [
            SponsorInput(
                id=s["id"],
                name=s["name"],
                available_cents=s["quota_cents"] - committed.get(s["id"], 0),
                projects=frozenset(projects.get(s["id"], set())),
            )
            for s in sponsors
        ]
        donation_inputs = [
            DonationInput(
                id=d["id"],
                donor_name=d["donor_name"],
                project=d["project"],
                amount_cents=d["amount_cents"],
            )
            for d in pending
        ]
        result = allocate(sponsor_inputs, donation_inputs)
        return result, pending, sponsors

    def create_trial(self) -> dict:
        with self.db.tx() as conn:
            version = get_state_version(conn)
            result, pending, sponsors = self._run_trial(conn)
            sponsor_order = {s["id"]: s for s in sponsors}
            committed = self._committed_by_sponsor(conn)

            donations_payload = []
            for donation in pending:
                lines = []
                inner = result.allocations.get(donation["id"], {})
                for sponsor_id in sorted(
                    inner, key=lambda sid: sponsor_order[sid]["id"]
                ):
                    lines.append(
                        {
                            "sponsor_id": sponsor_id,
                            "sponsor_name": sponsor_order[sponsor_id]["name"],
                            "amount_cents": inner[sponsor_id],
                        }
                    )
                donations_payload.append(
                    {
                        "donation_id": donation["id"],
                        "donor_name": donation["donor_name"],
                        "project": donation["project"],
                        "amount_cents": donation["amount_cents"],
                        "matched_cents": sum(l["amount_cents"] for l in lines),
                        "lines": lines,
                    }
                )

            sponsors_payload = []
            for sponsor in sponsors:
                used = result.sponsor_totals.get(sponsor["id"], 0)
                available = sponsor["quota_cents"] - committed.get(sponsor["id"], 0)
                sponsors_payload.append(
                    {
                        "sponsor_id": sponsor["id"],
                        "sponsor_name": sponsor["name"],
                        "available_cents": available,
                        "used_cents": used,
                        "remaining_cents": available - used,
                    }
                )

            trial_id = uuid.uuid4().hex
            payload = {
                "total_cents": result.total_cents,
                "donations": donations_payload,
                "sponsors": sponsors_payload,
            }
            now = _now()
            # 同一 state_version 的试算内容必然一致，快照按内容摘要去重：
            # 多个新试算号共用一份捐款与出资明细，不再各存整份 JSON。
            snapshot_id = snapshot_id_for(version, payload)
            exists = conn.execute(
                "SELECT 1 FROM trial_snapshots WHERE id = ?", (snapshot_id,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    "INSERT INTO trial_snapshots"
                    "(id, state_version, total_cents, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (snapshot_id, version, result.total_cents, now),
                )
                self._write_snapshot_children(conn, snapshot_id, payload)
            conn.execute(
                "INSERT INTO trials(id, state_version, snapshot_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (trial_id, version, snapshot_id, now),
            )
            return {
                "id": trial_id,
                "state_version": version,
                "created_at": now,
                "total_cents": result.total_cents,
                "donations": donations_payload,
                "sponsors": sponsors_payload,
            }

    @staticmethod
    def _write_snapshot_children(
        conn: sqlite3.Connection, snapshot_id: str, payload: dict
    ) -> None:
        for position, donation in enumerate(payload["donations"]):
            conn.execute(
                "INSERT INTO trial_snapshot_donations"
                "(snapshot_id, donation_id, position, donor_name, project, "
                " amount_cents, matched_cents) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    snapshot_id,
                    donation["donation_id"],
                    position,
                    donation["donor_name"],
                    donation["project"],
                    donation["amount_cents"],
                    donation["matched_cents"],
                ),
            )
            for line in donation["lines"]:
                conn.execute(
                    "INSERT INTO trial_snapshot_lines"
                    "(snapshot_id, donation_id, sponsor_id, sponsor_name, "
                    " amount_cents) VALUES (?, ?, ?, ?, ?)",
                    (
                        snapshot_id,
                        donation["donation_id"],
                        line["sponsor_id"],
                        line["sponsor_name"],
                        line["amount_cents"],
                    ),
                )
        for sponsor in payload["sponsors"]:
            conn.execute(
                "INSERT INTO trial_snapshot_sponsors"
                "(snapshot_id, sponsor_id, sponsor_name, available_cents, "
                " used_cents, remaining_cents) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    snapshot_id,
                    sponsor["sponsor_id"],
                    sponsor["sponsor_name"],
                    sponsor["available_cents"],
                    sponsor["used_cents"],
                    sponsor["remaining_cents"],
                ),
            )

    def get_trial(self, trial_id: str) -> dict:
        with self.db.tx() as conn:
            trial = conn.execute(
                "SELECT t.id, t.state_version, t.created_at, t.snapshot_id, "
                "s.total_cents FROM trials t "
                "JOIN trial_snapshots s ON s.id = t.snapshot_id "
                "WHERE t.id = ?",
                (trial_id,),
            ).fetchone()
            if trial is None:
                raise ApiError(404, "试算不存在")
            return self._trial_out(conn, trial)

    def _trial_out(self, conn: sqlite3.Connection, trial: sqlite3.Row) -> dict:
        donations = []
        for row in conn.execute(
            "SELECT donation_id, donor_name, project, amount_cents, matched_cents "
            "FROM trial_snapshot_donations WHERE snapshot_id = ? "
            "ORDER BY position",
            (trial["snapshot_id"],),
        ).fetchall():
            lines = [
                {
                    "sponsor_id": line["sponsor_id"],
                    "sponsor_name": line["sponsor_name"],
                    "amount_cents": line["amount_cents"],
                }
                for line in conn.execute(
                    "SELECT sponsor_id, sponsor_name, amount_cents "
                    "FROM trial_snapshot_lines "
                    "WHERE snapshot_id = ? AND donation_id = ? "
                    "ORDER BY sponsor_id",
                    (trial["snapshot_id"], row["donation_id"]),
                ).fetchall()
            ]
            donations.append(
                {
                    "donation_id": row["donation_id"],
                    "donor_name": row["donor_name"],
                    "project": row["project"],
                    "amount_cents": row["amount_cents"],
                    "matched_cents": row["matched_cents"],
                    "lines": lines,
                }
            )
        sponsors = [
            {
                "sponsor_id": row["sponsor_id"],
                "sponsor_name": row["sponsor_name"],
                "available_cents": row["available_cents"],
                "used_cents": row["used_cents"],
                "remaining_cents": row["remaining_cents"],
            }
            for row in conn.execute(
                "SELECT sponsor_id, sponsor_name, available_cents, used_cents, "
                "remaining_cents FROM trial_snapshot_sponsors "
                "WHERE snapshot_id = ? ORDER BY sponsor_id",
                (trial["snapshot_id"],),
            ).fetchall()
        ]
        return {
            "id": trial["id"],
            "state_version": trial["state_version"],
            "created_at": trial["created_at"],
            "total_cents": trial["total_cents"],
            "donations": donations,
            "sponsors": sponsors,
        }

    # ---------- 开单 ----------

    def _voucher_out(self, conn: sqlite3.Connection, voucher_id: int) -> dict:
        row = conn.execute(
            "SELECT * FROM vouchers WHERE id = ?", (voucher_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "汇款单不存在")
        donation = conn.execute(
            "SELECT refunded_at FROM donations WHERE id = ?", (row["donation_id"],)
        ).fetchone()
        line_rows = conn.execute(
            "SELECT * FROM voucher_lines WHERE voucher_id = ? ORDER BY id",
            (voucher_id,),
        ).fetchall()
        lines = [
            {
                "sponsor_id": lr["sponsor_id"],
                "sponsor_name": lr["sponsor_name"],
                "amount_cents": lr["amount_cents"],
                "released": lr["released_at"] is not None,
                "released_at": lr["released_at"],
            }
            for lr in line_rows
        ]
        return {
            "id": row["id"],
            "donation_id": row["donation_id"],
            "trial_id": row["trial_id"],
            "total_cents": row["total_cents"],
            "donor_name": row["donor_name"],
            "project": row["project"],
            "donation_amount_cents": row["donation_amount_cents"],
            "created_at": row["created_at"],
            "donation_refunded": donation["refunded_at"] is not None,
            "donation_refunded_at": donation["refunded_at"],
            "fully_released": all(l["released"] for l in lines) if lines else True,
            "lines": lines,
        }

    def issue_voucher(self, trial_id: str, donation_id: int) -> Tuple[dict, bool]:
        """返回 (单据, 是否新建)。同一笔捐款已有单据时返回原单。"""

        with self.db.tx() as conn:
            existing = conn.execute(
                "SELECT id FROM vouchers WHERE donation_id = ?", (donation_id,)
            ).fetchone()
            if existing is not None:
                # 同笔重报：取原单，不重算、不重复锁定。
                return self._voucher_out(conn, existing["id"]), False

            trial = conn.execute(
                "SELECT id, state_version, snapshot_id FROM trials WHERE id = ?",
                (trial_id,),
            ).fetchone()
            if trial is None:
                raise ApiError(404, "试算不存在")
            version = get_state_version(conn)
            if trial["state_version"] != version:
                raise ApiError(
                    409,
                    "试算已过期：待配捐款或可用额度已变动，请重新试算",
                )

            donation = conn.execute(
                "SELECT * FROM donations WHERE id = ?", (donation_id,)
            ).fetchone()
            if donation is None:
                raise ApiError(404, "捐款不存在")
            if donation["refunded_at"] is not None:
                raise ApiError(409, "该捐款已退捐，不能开单")

            # 凭 (snapshot_id, donation_id) 主键直取该笔明细，不扫描或解码
            # 同快照中的其他捐款。
            entry = conn.execute(
                "SELECT matched_cents FROM trial_snapshot_donations "
                "WHERE snapshot_id = ? AND donation_id = ?",
                (trial["snapshot_id"], donation_id),
            ).fetchone()
            if entry is None:
                raise ApiError(409, "该捐款不在本次试算范围内，请重新试算")
            lines = conn.execute(
                "SELECT sponsor_id, sponsor_name, amount_cents "
                "FROM trial_snapshot_lines "
                "WHERE snapshot_id = ? AND donation_id = ? "
                "ORDER BY sponsor_id",
                (trial["snapshot_id"], donation_id),
            ).fetchall()
            if not lines:
                raise ApiError(409, "该捐款在本次试算中没有可配捐额度")

            # 锁定快照金额，逐个核对赞助方额度未被动用。
            committed = self._committed_by_sponsor(conn)
            for line in lines:
                sponsor = conn.execute(
                    "SELECT quota_cents FROM sponsors WHERE id = ?",
                    (line["sponsor_id"],),
                ).fetchone()
                if sponsor is None:
                    raise ApiError(409, "试算中的赞助方已不存在")
                available = sponsor["quota_cents"] - committed.get(
                    line["sponsor_id"], 0
                )
                if line["amount_cents"] > available:
                    raise ApiError(
                        409,
                        f"赞助方 {line['sponsor_name']} 可用额度不足，请重新试算",
                    )

            total = sum(l["amount_cents"] for l in lines)
            now = _now()
            cur = conn.execute(
                "INSERT INTO vouchers(donation_id, trial_id, state_version_at_issue, "
                "total_cents, donor_name, project, donation_amount_cents, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    donation_id,
                    trial_id,
                    version,
                    total,
                    donation["donor_name"],
                    donation["project"],
                    donation["amount_cents"],
                    now,
                ),
            )
            voucher_id = int(cur.lastrowid)
            for line in lines:
                conn.execute(
                    "INSERT INTO voucher_lines(voucher_id, sponsor_id, sponsor_name, "
                    "amount_cents) VALUES (?, ?, ?, ?)",
                    (
                        voucher_id,
                        line["sponsor_id"],
                        line["sponsor_name"],
                        line["amount_cents"],
                    ),
                )
            # 开单改变了待配捐款集合与赞助方可用额度，旧试算全部作废。
            bump_state_version(conn)
            return self._voucher_out(conn, voucher_id), True

    def get_voucher(self, voucher_id: int) -> dict:
        with self.db.tx() as conn:
            return self._voucher_out(conn, voucher_id)

    def list_vouchers(self) -> List[dict]:
        with self.db.tx() as conn:
            ids = [
                r["id"]
                for r in conn.execute("SELECT id FROM vouchers ORDER BY id").fetchall()
            ]
            return [self._voucher_out(conn, i) for i in ids]

    # ---------- 退捐 ----------

    def refund_donation(self, donation_id: int, reason: Optional[str]) -> dict:
        with self.db.tx() as conn:
            donation = conn.execute(
                "SELECT * FROM donations WHERE id = ?", (donation_id,)
            ).fetchone()
            if donation is None:
                raise ApiError(404, "捐款不存在")
            if donation["refunded_at"] is not None:
                raise ApiError(409, "该捐款已退捐，请勿重复登记")
            conn.execute(
                "UPDATE donations SET refunded_at = ?, refund_reason = ? "
                "WHERE id = ?",
                (_now(), reason, donation_id),
            )
            # 退捐改变了待配捐款集合，旧试算作废。
            bump_state_version(conn)
            return self._donation_out(conn, donation_id)

    # ---------- 赞助方额度释放 ----------

    def release_sponsor_line(
        self, voucher_id: int, sponsor_id: int
    ) -> dict:
        with self.db.tx() as conn:
            voucher = conn.execute(
                "SELECT * FROM vouchers WHERE id = ?", (voucher_id,)
            ).fetchone()
            if voucher is None:
                raise ApiError(404, "汇款单不存在")
            line = conn.execute(
                "SELECT * FROM voucher_lines WHERE voucher_id = ? AND sponsor_id = ?",
                (voucher_id, sponsor_id),
            ).fetchone()
            if line is None:
                raise ApiError(404, "该汇款单上没有这家赞助方的出资")

            if line["released_at"] is not None:
                # 重复登记：原样返回，不重复释放。
                return {
                    "voucher_id": voucher_id,
                    "sponsor_id": sponsor_id,
                    "released": True,
                    "already_released": True,
                    "released_at": line["released_at"],
                    "sponsor_available_cents": self._sponsor_available(
                        conn, sponsor_id
                    ),
                }

            now = _now()
            conn.execute(
                "UPDATE voucher_lines SET released_at = ? WHERE id = ?",
                (now, line["id"]),
            )
            # 释放额度改变可用额度，旧试算作废。
            bump_state_version(conn)
            return {
                "voucher_id": voucher_id,
                "sponsor_id": sponsor_id,
                "released": True,
                "already_released": False,
                "released_at": now,
                "sponsor_available_cents": self._sponsor_available(conn, sponsor_id),
            }
