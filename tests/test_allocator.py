"""用穷举校验配捐算法：总额最大，且总额相同时按入账顺序逐笔最大。"""

from __future__ import annotations

import itertools
import random

from app.allocator import DonationInput, SponsorInput, allocate


def _brute_force(sponsors, donations):
    counts = len(sponsors)
    per_donation_options = []
    for donation in donations:
        options = []
        # 枚举每家出资；不合资格的项目只能出 0，合计不超过捐款额。
        eligible = [
            donation.project in sponsor.projects for sponsor in sponsors
        ]
        for combo in itertools.product(
            range(donation.amount_cents + 1), repeat=counts
        ):
            if any(amt > 0 and not eligible[si] for si, amt in enumerate(combo)):
                continue
            if sum(combo) <= donation.amount_cents:
                options.append(combo)
        per_donation_options.append(options)

    best_key = None
    best_total = None
    for assignment in itertools.product(*per_donation_options):
        used = [0] * counts
        ok = True
        for combo in assignment:
            for si, amt in enumerate(combo):
                used[si] += amt
        for si, sponsor in enumerate(sponsors):
            if used[si] > sponsor.available_cents:
                ok = False
                break
        if not ok:
            continue
        per_donation = [sum(combo) for combo in assignment]
        total = sum(per_donation)
        # 主目标总额；次目标逐笔（按入账顺序）最大；再次按赞助方登记顺序。
        sponsor_used = tuple(used)  # 越大越靠前登记越优先用
        key = (total, tuple(per_donation), sponsor_used)
        if best_key is None or key > best_key:
            best_key = key
            best_total = (assignment, per_donation, total)
    return best_total


def _random_instance(rng, n_sponsors, n_donations, max_amount, projects):
    sponsors = []
    for si in range(n_sponsors):
        quota = rng.randint(0, max_amount * n_donations)
        chosen = frozenset(
            p for p in projects if rng.random() < 0.6
        ) or frozenset([rng.choice(projects)])
        sponsors.append(
            SponsorInput(id=si + 1, name=f"S{si}", available_cents=quota, projects=chosen)
        )
    donations = []
    for di in range(n_donations):
        donations.append(
            DonationInput(
                id=di + 1,
                donor_name=f"D{di}",
                project=rng.choice(projects),
                amount_cents=rng.randint(1, max_amount),
            )
        )
    return sponsors, donations


def test_allocator_matches_brute_force():
    rng = random.Random(20261130)
    projects = ["p1", "p2", "p3"]
    for n_sponsors in (1, 2, 3):
        for n_donations in (1, 2, 3):
            for _ in range(40):
                sponsors, donations = _random_instance(
                    rng, n_sponsors, n_donations, 3, projects
                )
                expected = _brute_force(sponsors, donations)
                result = allocate(sponsors, donations)
                expected_total = expected[2] if expected else 0
                assert result.total_cents == expected_total, (
                    sponsors,
                    donations,
                    result,
                    expected,
                )
                expected_per = expected[1] if expected else [0] * n_donations
                actual_per = [
                    result.donation_total(d.id) for d in donations
                ]
                assert actual_per == expected_per, (
                    sponsors,
                    donations,
                    actual_per,
                    expected_per,
                )
                # 赞助方登记顺序上的并列再校验（总额与逐笔都相同时）。
                if expected:
                    expected_used = [0] * n_sponsors
                    for combo in expected[0]:
                        for si, amt in enumerate(combo):
                            expected_used[si] += amt
                    actual_used = [
                        result.sponsor_totals.get(s.id, 0) for s in sponsors
                    ]
                    assert actual_used == expected_used, (
                        sponsors,
                        donations,
                        actual_used,
                        expected_used,
                    )


def test_tie_prefers_earlier_donation_not_just_total():
    # 同总额两种分法：把先入账的 D1 配满。
    sponsors = [
        SponsorInput(id=1, name="S1", available_cents=5, projects=frozenset({"p"})),
    ]
    donations = [
        DonationInput(id=1, donor_name="D1", project="p", amount_cents=5),
        DonationInput(id=2, donor_name="D2", project="p", amount_cents=5),
    ]
    result = allocate(sponsors, donations)
    assert result.total_cents == 5
    assert result.donation_total(1) == 5
    assert result.donation_total(2) == 0
