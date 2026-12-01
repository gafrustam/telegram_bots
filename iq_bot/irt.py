"""Psychometric core: 3PL item model, item information, and the higher-order model.

Scale: every domain ability theta_k is in SD units of the person's own age group (mean 0, SD 1).
Items are calibrated on the young-adult reference scale ("raw" theta); the age offset mu_k(age)
maps one to the other: raw = mu_k(age) + theta_k (see norms.py).

Higher-order model (one general factor g, as in CHC / WAIS factor models):
    theta_k = lambda_k * g + sqrt(1 - lambda_k^2) * e_k,   g, e_k ~ N(0, 1)
All responses are combined in one posterior over g and the domain abilities, integrated on grids.
This gives the full-scale composite with an honest standard error, and lets a shortened test
(fewer domains) still estimate the full-scale IQ, only with a wider interval.
"""

import math

import numpy as np

T_GRID = np.linspace(-5.0, 5.0, 101)   # domain ability grid, step 0.1
G_GRID = np.linspace(-4.5, 4.5, 61)    # general factor grid, step 0.15


def p_correct(theta, a: float, b: float, c: float):
    return c + (1.0 - c) / (1.0 + np.exp(-a * (theta - b)))


def information(theta, a: float, b: float, c: float):
    """Fisher information of a 3PL item (c=0 gives the 2PL)."""
    p = p_correct(theta, a, b, c)
    return a * a * ((1.0 - p) / p) * ((p - c) / (1.0 - c)) ** 2


def best_difficulty(theta: float, a: float, c: float) -> float:
    """Difficulty b at which a 3PL item is most informative for this theta (Birnbaum)."""
    return theta + math.log((1.0 + math.sqrt(1.0 + 8.0 * c)) / 2.0) / a


def log_likelihood(responses, raw_grid):
    """responses: iterable of (a, b, c, u) with u in {0, 1}; returns log L on raw_grid."""
    ll = np.zeros_like(raw_grid)
    for a, b, c, u in responses:
        p = np.clip(p_correct(raw_grid, a, b, c), 1e-9, 1 - 1e-9)
        ll += np.log(p) if u else np.log1p(-p)
    return ll


def composite_sd(loadings: dict) -> float:
    """SD of the unit-weighted sum of all domain abilities in the population."""
    lam = np.array(list(loadings.values()))
    return math.sqrt(len(lam) + lam.sum() ** 2 - (lam ** 2).sum())


def posterior(responses: dict, loadings: dict, offsets: dict) -> dict:
    """Joint posterior of the higher-order model.

    responses: domain -> list of (a, b, c, u);  loadings: domain -> lambda;  offsets: domain -> mu (raw = mu + theta).
    Domains without responses are still part of the composite (inferred through g).
    Returns {"g": (mean, sd), "domains": {k: (mean, sd)}, "composite": (mean, sd)} in age-normed SD units;
    the composite is the unit-weighted sum of all domains in `loadings`, standardized to SD 1.
    """
    T, G = T_GRID, G_GRID
    log_g = -0.5 * G ** 2
    cond = {}
    for k, lam in loadings.items():
        s2 = 1.0 - lam * lam
        dens = np.exp(-0.5 * (T[None, :] - lam * G[:, None]) ** 2 / s2)          # [G, T]
        resp = responses.get(k) or []
        if resp:
            ll = log_likelihood(resp, offsets.get(k, 0.0) + T)
            lik = np.exp(ll - ll.max())
        else:
            lik = np.ones_like(T)
        w = dens * lik[None, :]
        m = w.sum(axis=1)
        e1 = (w * T).sum(axis=1) / m
        e2 = (w * T * T).sum(axis=1) / m
        # normalising constant of dens is the same for every g: it cancels
        log_g += np.log(m + 1e-300)
        cond[k] = (e1, e2)
    pg = np.exp(log_g - log_g.max())
    pg /= pg.sum()

    eg = float((pg * G).sum())
    sg = math.sqrt(max(float((pg * G * G).sum()) - eg * eg, 0.0))
    domains = {}
    ec_g = np.zeros_like(G)
    vc_g = np.zeros_like(G)
    for k, (e1, e2) in cond.items():
        m = float((pg * e1).sum())
        v = float((pg * e2).sum()) - m * m
        domains[k] = (m, math.sqrt(max(v, 0.0)))
        ec_g += e1
        vc_g += e2 - e1 * e1          # given g the domains are independent
    ec = float((pg * ec_g).sum())
    vc = float((pg * (vc_g + ec_g ** 2)).sum()) - ec * ec
    sd_pop = composite_sd(loadings)
    return {
        "g": (eg, sg),
        "domains": domains,
        "composite": (ec / sd_pop, math.sqrt(max(vc, 0.0)) / sd_pop),
    }


def to_iq(z: float) -> float:
    return 100.0 + 15.0 * z


def percentile(z: float) -> float:
    return 50.0 * (1.0 + math.erf(z / math.sqrt(2.0)))
