# ci-router

Routes CI jobs across my private repos to GitHub-hosted runners **only** when (a) the self-hosted
fleet for that lane is jammed and (b) the shared included-minutes pool is under a monthly pace line.
Otherwise everything stays on self-hosted.

## How it works
Every 10 min `router.py`:
1. Reads this month's Actions usage (`/users/{owner}/settings/billing/usage`), counting private repos only
   (public-repo minutes are free), macOS weighted 10x.
2. Allowance for a lane = `min(hard_stop, cap * month_fraction + burst) * (1 - 0.1 * (priority - 1))`.
3. Per lane: idle online runners, queued jobs whose labels equal the lane's labels, oldest wait.
   - `overflow` lanes go hosted when 0 runners are idle and ≥2 jobs wait (or one waited ≥10 min);
     they come back once ≥2 runners are idle.
   - `prefer_hosted` lanes go hosted whenever the budget allows.
   - `fast_pool` lanes never use hosted minutes and never write labels: they write which matrix slots may use the
     fast pool (`,1,2,3,` = one per idle runner carrying all `fast_labels`, nothing queued there; `none` otherwise).
     The workflow owns both label lists, e.g.
     `contains(vars.CI_SHARD_FAST_SHARDS, format(',{0},', matrix.shard)) && fromJSON('[...fast...]') || fromJSON('[...general...]')`.
4. Writes the lane's repo variable: `["ubuntu-latest"]` or the lane's self-hosted labels.

To turn hosted overflow off entirely, set `hard_stop_minutes = 0` in the config: every lane's allowance becomes 0,
so `overflow` and `prefer_hosted` lanes stay (or return) on self-hosted. `fast_pool` lanes are unaffected, as they
never use hosted minutes. Raise the value again to re-enable overflow.

Fail-safe everywhere: unreadable billing, unreadable lane, missing variable ⇒ self-hosted.
The account's $0 Actions budget remains the hard backstop; the router stops well before it.

Workflows consume it as (manual override first, router second, self-hosted default last):

```yaml
runs-on: ${{ fromJSON(vars.CI_LIGHT_RUNNER || vars.CI_OVERFLOW_LIGHT_RUNNER || '["self-hosted","macOS","tb-light"]') }}
```

## Setup
- Auth, either:
  - **GitHub App** (e.g. reuse the merge bot): secrets `ROUTER_APP_ID` + `ROUTER_APP_PRIVATE_KEY`; the app's
    installation must cover the routed repos with Administration (read), Actions (read), Variables (read & write).
    Plus `ROUTER_BILLING_TOKEN`: fine-grained PAT with only the account permission Plan (read) — App installation
    tokens cannot read a personal account's billing usage.
  - **or one PAT** `ROUTER_TOKEN`: fine-grained, resource owner = me, the routed repos, Administration (read),
    Actions (read), Variables (read & write) + account permission Plan (read).
  - Billing unreadable ⇒ every lane stays self-hosted (fail-safe).
- Variable `ROUTER_APPLY=true` to leave dry-run mode.
- Secret `ROUTER_CONFIG`: the real TOML config (see `config.example.toml`); kept secret so private repo names stay out of this public repo. Local dry run: `GH_TOKEN=$(gh auth token) python3 router.py --config config.toml`.
