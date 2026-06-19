"""Weighted ranking for travel options (carbon + price + preference fit).

Kept separate so the weights stay auditable in one place and easy to unit-test.
"""

from typing import Any, Dict, List

# Rows sum to 1.0 so scores stay comparable across preference levels.
PREFERENCE_WEIGHTS = {
    "strict": {"carbon": 0.70, "price": 0.15, "preference_fit": 0.15},
    "balanced": {"carbon": 0.45, "price": 0.35, "preference_fit": 0.20},
    "flexible": {"carbon": 0.20, "price": 0.60, "preference_fit": 0.20},
}


def _normalise(value: float, worst: float, best: float) -> float:
    """Map a raw value onto 0–1 where 1 is best. Returns neutral 0.5 when
    worst == best, since that dimension carries no signal."""
    if worst == best:
        return 0.5
    score = (worst - value) / (worst - best)
    return max(0.0, min(1.0, score))


def rank_options(
    options: List[Dict[str, Any]], sustainability_level: str
) -> List[Dict[str, Any]]:
    """Score and sort travel options, best first.

    Each option needs kg_co2e and price_eur, and optionally preference_fit
    (0–1, default 0.5). Attaches a 0–100 eco_rank and a traffic-light band
    for the frontend.
    """
    weights = PREFERENCE_WEIGHTS.get(
        (sustainability_level or "balanced").lower(), PREFERENCE_WEIGHTS["balanced"]
    )

    # Normalise within the candidate set, not against global constants:
    # "low-carbon" only means anything relative to the actual alternatives.
    carbons = [o["kg_co2e"] for o in options if o.get("kg_co2e") is not None]
    prices = [o["price_eur"] for o in options if o.get("price_eur") is not None]
    worst_c, best_c = (max(carbons), min(carbons)) if carbons else (1.0, 1.0)
    worst_p, best_p = (max(prices), min(prices)) if prices else (1.0, 1.0)

    ranked = []
    for opt in options:
        c_score = (
            _normalise(opt["kg_co2e"], worst_c, best_c)
            if opt.get("kg_co2e") is not None
            else 0.0  # unknown emissions get penalised, not hidden
        )
        p_score = (
            _normalise(opt["price_eur"], worst_p, best_p)
            if opt.get("price_eur") is not None
            else 0.5
        )
        fit = opt.get("preference_fit", 0.5)

        total = (
            weights["carbon"] * c_score
            + weights["price"] * p_score
            + weights["preference_fit"] * fit
        )
        scored = dict(opt)
        scored["eco_rank"] = round(total * 100)
        scored["carbon_band"] = band_for(c_score)
        ranked.append(scored)

    return sorted(ranked, key=lambda o: o["eco_rank"], reverse=True)


def band_for(carbon_score: float) -> str:
    """Bucket the carbon score into green/amber/red. Thresholds chosen so a
    typical flight-vs-train comparison lands the train green, the flight red."""
    if carbon_score >= 0.66:
        return "green"
    if carbon_score >= 0.33:
        return "amber"
    return "red"
