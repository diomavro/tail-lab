import { useState } from 'react'
import type { PortfolioLeg } from '../api/book'
import type { UniverseMember } from '../api/client'
import { StatK } from '../shared/StatK'
import { useAction } from '../shared/useAction'
import { Th } from '../components/putlab/Th'
import { EquityCurve } from './EquityCurve'
import { fmtDollar, fmtPct } from '../components/putlab/format'
import { PUTLAB_TENORS, type PutLabControls } from '../components/putlab/types'
import { StandaloneNote } from '../components/putlab/StandaloneNote'
import { backtestBasket, screenFragileBasket } from './actions'
import {
  ADDED_LEG,
  assetOptions,
  BASKET_SIZES,
  basketOutcome,
  DEFAULT_LEGS,
  diversificationSaved,
  sharePct,
  VERDICT_LABEL,
  VERDICT_TAG,
  withLeg,
  withoutLeg,
} from './basket'

// Mix a basket of OOM-put legs into one hedge and see the blended result --
// combined P&L, the diversification effect (combined drawdown vs the legs'
// summed), and each leg's contribution + verdict.
//
// Behaviour is unchanged from the panel this replaces; the styling moved to
// .pl-* and the weight copy was corrected. A weight is a share of TOTAL CAPITAL
// OVER THE WINDOW, so a leg's per-roll budget is `notional x share / n_cycles`.
// Reading the share as a per-roll figure instead makes total premium scale with
// roll count, which lets a short-tenor leg silently dominate the basket.
//
// Both buttons are actions (actions.ts): a run keeps going while the tab is
// hidden, and only the next run aborts it. The shell keys this panel on the
// rail's years, so a years change elsewhere mounts a fresh one, with fresh
// action handles: a run started before it can never show under the new window.

export function Portfolio({
  universe,
  controls,
}: {
  universe: UniverseMember[]
  controls: PutLabControls
}) {
  const [legs, setLegs] = useState<PortfolioLeg[]>(DEFAULT_LEGS)
  const [notional, setNotional] = useState(10000)
  const [years, setYears] = useState(controls.years)
  const [basketK, setBasketK] = useState(5)
  const [backtest, runBacktest] = useAction(backtestBasket)
  const [screen, runScreen] = useAction(screenFragileBasket)
  // A failed screen's message, shown in place of the last result until the
  // next backtest starts (basketOutcome).
  const [screenFailure, setScreenFailure] = useState<string | null>(null)

  const options = assetOptions(universe)

  const setLeg = (i: number, patch: Partial<PortfolioLeg>) => setLegs((ls) => withLeg(ls, i, patch))
  const addLeg = () => setLegs((ls) => [...ls, ADDED_LEG])
  const removeLeg = (i: number) => setLegs((ls) => withoutLeg(ls, i))

  const run = (useLegs: PortfolioLeg[] = legs) => {
    setScreenFailure(null)
    void runBacktest({ legs: useLegs, notional, years })
  }

  const loadFragileBasket = () => {
    void runScreen({ k: basketK, years }).then((settled) => {
      if (settled === null) return // a newer screen took over
      if (settled.status !== 'ready') {
        setScreenFailure(settled.message)
        return
      }
      setLegs(settled.data)
      run(settled.data)
    })
  }

  const { result: r, error } = basketOutcome(backtest, screenFailure)
  const saved = r ? diversificationSaved(r) : 0
  const screening = screen.status === 'loading'
  const busy = backtest.status === 'loading' || screening

  return (
    <div>
      <h2 style={{ marginBottom: 4 }}>Mix a basket of puts</h2>
      <StandaloneNote />
      <p className="pl-lede" style={{ marginBottom: 20 }}>
        Blend several OOM-put legs into one hedge and read the combined P&amp;L against the legs&rsquo;
        summed drawdown &mdash; that gap is diversification. Each leg&rsquo;s weight is its{' '}
        <strong>share of total capital over the window</strong>, so its per-roll budget is{' '}
        <span className="pl-formula">notional × share ÷ n_cycles</span>. Read the share as a
        per-roll figure instead and total premium scales with roll count, which lets a short-tenor
        leg quietly dominate.
      </p>

      <div className="pl-leg-actions">
        <button
          type="button"
          className="pl-btn pl-btn-secondary"
          onClick={loadFragileBasket}
          disabled={busy}
        >
          {screening ? 'Screening…' : 'Load the fragile basket'}
        </button>
        <div className="pl-field">
          <label id="pl-basket-k">Basket size</label>
          <div className="pl-seg" role="radiogroup" aria-labelledby="pl-basket-k">
            {BASKET_SIZES.map((k) => (
              <label className="pl-seg-opt" key={k}>
                <input
                  type="radio"
                  name="pl-basket-k"
                  checked={basketK === k}
                  onChange={() => setBasketK(k)}
                />
                Top {k}
              </label>
            ))}
          </div>
        </div>
        <span className="pl-micro">
          Equal-weight puts on the K most fragile names &mdash; the timing-free strategy as one
          basket, screened live.
        </span>
      </div>

      <div className="pl-legs">
        {legs.map((leg, i) => (
          <div className="pl-leg" key={i}>
            <div className="pl-field">
              <label htmlFor={`pl-leg-asset-${i}`}>Name</label>
              <select
                id={`pl-leg-asset-${i}`}
                className="pl-input"
                value={leg.asset}
                onChange={(e) => setLeg(i, { asset: e.target.value })}
              >
                {options.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
            </div>
            <div className="pl-field">
              <label htmlFor={`pl-leg-oom-${i}`}>% OOM</label>
              <input
                id={`pl-leg-oom-${i}`}
                className="pl-input"
                type="number"
                min={1}
                max={25}
                value={leg.moneyness_pct}
                onChange={(e) => setLeg(i, { moneyness_pct: +e.target.value })}
              />
            </div>
            <div className="pl-field">
              <label htmlFor={`pl-leg-tenor-${i}`}>Tenor</label>
              <select
                id={`pl-leg-tenor-${i}`}
                className="pl-input"
                value={leg.tenor_weeks}
                onChange={(e) => setLeg(i, { tenor_weeks: +e.target.value })}
              >
                {PUTLAB_TENORS.map((t) => (
                  <option key={t.weeks} value={t.weeks}>
                    {t.label}
                  </option>
                ))}
              </select>
            </div>
            <div className="pl-field">
              <label htmlFor={`pl-leg-wt-${i}`}>
                Weight ({sharePct(leg.weight, legs)}%)
              </label>
              <input
                id={`pl-leg-wt-${i}`}
                className="pl-input"
                type="number"
                min={0}
                step={1}
                value={leg.weight}
                onChange={(e) => setLeg(i, { weight: +e.target.value })}
              />
            </div>
            <button
              type="button"
              className="pl-btn pl-btn-icon pl-btn-secondary"
              onClick={() => removeLeg(i)}
              aria-label="Remove leg"
              disabled={legs.length <= 1}
            >
              &times;
            </button>
          </div>
        ))}
      </div>

      <div className="pl-leg-actions">
        <button type="button" className="pl-btn pl-btn-secondary" onClick={addLeg}>
          Add leg
        </button>
        <div className="pl-field">
          <label htmlFor="pl-pf-notional">Total capital, $</label>
          <input
            id="pl-pf-notional"
            className="pl-input"
            type="number"
            min={100}
            step={1000}
            value={notional}
            onChange={(e) => setNotional(+e.target.value)}
          />
        </div>
        <div className="pl-field">
          <label htmlFor="pl-pf-years">Years</label>
          <input
            id="pl-pf-years"
            className="pl-input"
            type="number"
            min={1}
            max={20}
            value={years}
            onChange={(e) => setYears(+e.target.value)}
          />
        </div>
        <button
          type="button"
          className="pl-btn pl-btn-primary"
          onClick={() => run()}
          disabled={busy || legs.length === 0}
        >
          {backtest.status === 'loading' ? 'Backtesting…' : 'Backtest the basket'}
        </button>
      </div>

      {error !== null && (
        <p className="pl-status pl-status-error" role="alert">
          {error}
        </p>
      )}

      {r && (
        <>
          <div className="pl-stats">
            <div>
              <StatK concept="roi_on_premium">Return on premium</StatK>
              <div className={`pl-stat-v ${r.roi_on_premium >= 0 ? 'pl-pos' : 'pl-neg'}`}>
                {fmtPct(r.roi_on_premium)}
              </div>
              <div className="pl-stat-note">
                {fmtPct(r.annualized_return)}/yr &middot;{' '}
                <span className={VERDICT_TAG[r.verdict]}>{VERDICT_LABEL[r.verdict]}</span>
              </div>
            </div>
            <div>
              <StatK concept="net_pnl">Net P&amp;L</StatK>
              <div className={`pl-stat-v ${r.net_pnl >= 0 ? 'pl-pos' : 'pl-neg'}`}>
                {fmtDollar(r.net_pnl)}
              </div>
              <div className="pl-stat-note">on {fmtDollar(r.total_premium)} premium</div>
            </div>
            <div>
              <StatK concept="bleed">Combined bleed</StatK>
              <div className="pl-stat-v pl-neg">{fmtDollar(r.combined_max_drawdown)}</div>
              <div className="pl-stat-note">worst drawdown of the mix</div>
            </div>
            <div>
              <StatK concept="diversification">Diversification</StatK>
              <div className="pl-stat-v">{fmtDollar(saved)}</div>
              <div className="pl-stat-note">
                shallower than the legs&rsquo; summed {fmtDollar(r.sum_individual_max_drawdown)}
              </div>
            </div>
          </div>

          <section className="pl-section">
            <div className="pl-section-head">
              <h3>Combined P&amp;L</h3>
            </div>
            <p className="pl-note" style={{ marginBottom: 12 }}>
              Every leg&rsquo;s realized P&amp;L, summed on one date axis.
            </p>
            <EquityCurve equityCurve={r.equity_curve} cycles={[]} />
          </section>

          <section className="pl-section">
            <div className="pl-section-head">
              <h3>The legs</h3>
            </div>
            <div className="pl-scroll">
              <table className="pl-table" aria-label="Basket legs">
                <thead>
                  <tr>
                    <th data-noexplain="name">Leg</th>
                    <Th concept="leg_weight" className="num">Weight</Th>
                    <Th concept="leg_premium" className="num">Premium</Th>
                    <Th concept="roi_on_premium" className="num">Return</Th>
                    <Th concept="annualized_return" className="num">/yr</Th>
                    <Th concept="rolls_count" className="num">Rolls</Th>
                    <Th concept="verdict" className="num">Verdict</Th>
                  </tr>
                </thead>
                <tbody>
                  {r.legs.map((leg) => (
                    <tr key={leg.asset}>
                      <td className="nowrap">{leg.name}</td>
                      <td className="num dim">{Math.round(leg.weight * 100)}%</td>
                      <td className="num dim">{fmtDollar(leg.total_premium)}</td>
                      <td className={`num bold ${leg.roi_on_premium >= 0 ? 'pl-pos' : 'pl-neg'}`}>
                        {fmtPct(leg.roi_on_premium)}
                      </td>
                      <td className="num dim">{fmtPct(leg.annualized_return)}</td>
                      <td className="num dim">{leg.n_cycles}</td>
                      <td className="num">
                        <span className={VERDICT_TAG[leg.verdict]}>
                          {VERDICT_LABEL[leg.verdict]}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  )
}
