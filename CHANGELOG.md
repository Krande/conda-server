# CHANGELOG


## v0.10.0 (2026-12-20)

### Features

- Report server failures as GitHub/Forgejo issues
  ([#30](https://github.com/Krande/conda-server/pull/30),
  [`d2d1532`](https://github.com/Krande/conda-server/commit/d2d1532b8087b219f4a3b8218be5c64e5b0381da))


## v0.9.3 (2026-12-19)

### Bug Fixes

- **indexer**: Abort reindex when a repodata.json read fails instead of deleting rows
  ([#29](https://github.com/Krande/conda-server/pull/29),
  [`0d11acb`](https://github.com/Krande/conda-server/commit/0d11acb233b722656e5f1d6e953dfad3f11e9eb7))


## v0.9.2 (2026-12-19)

### Bug Fixes

- Serve CEP-16 shards at the subdir root as well as under shards/
  ([#31](https://github.com/Krande/conda-server/pull/31),
  [`d5bc5d8`](https://github.com/Krande/conda-server/commit/d5bc5d8f9e49cc4451ebc12743dd6396718bbb35))

### Chores

- **ci**: Run pr-review on pull_request and tag-on-merge on push, deputy v0.13.0
  ([#32](https://github.com/Krande/conda-server/pull/32),
  [`beae48f`](https://github.com/Krande/conda-server/commit/beae48f38e992057f0f3af9b98a891797a2b4bb0))


## v0.9.1 (2026-10-21)

### Bug Fixes

- Show token prefix in the API tokens list ([#28](https://github.com/Krande/conda-server/pull/28),
  [`3791d1a`](https://github.com/Krande/conda-server/commit/3791d1a9399bc5c1d076531e3ac46ceee90f71bb))

### Chores

- **ci**: Bump deputy to v0.9.0 ([#27](https://github.com/Krande/conda-server/pull/27),
  [`0b0417b`](https://github.com/Krande/conda-server/commit/0b0417bd97c683c4f9bab160dc2bad1a4e4cc0d3))

- **docs**: Generated UI screenshots, a user-facing README, and DEVELOPERS.md
  ([#26](https://github.com/Krande/conda-server/pull/26),
  [`f35eff4`](https://github.com/Krande/conda-server/commit/f35eff444be6031e3afdae49273caac598e881ec))


## v0.9.0 (2026-09-29)

### Features

- Account-menu appearance settings, 180-day token default, rattler-build publishing
  ([#25](https://github.com/Krande/conda-server/pull/25),
  [`99d9b2a`](https://github.com/Krande/conda-server/commit/99d9b2a67c621c70595f2a70b1421e36c4698156))


## v0.8.4 (2026-08-28)

### Bug Fixes

- Keep published hashes describing the bytes actually in storage
  ([#24](https://github.com/Krande/conda-server/pull/24),
  [`2fd0da0`](https://github.com/Krande/conda-server/commit/2fd0da0a3a13e53043486dd2bb442ce1950ff9a7))

- Pin gitpython<3.1.60 in the deputy install steps
  ([#22](https://github.com/Krande/conda-server/pull/22),
  [`d9f21cc`](https://github.com/Krande/conda-server/commit/d9f21ccb11d3c3eeaab68201aa44dec550a6cce7))

### Chores

- **ci**: Bump deputy to v0.5.2 and drop the inline gitpython pin
  ([#23](https://github.com/Krande/conda-server/pull/23),
  [`8e62cfc`](https://github.com/Krande/conda-server/commit/8e62cfc008f4b90ccc43c499fafc402f61ea8edd))


## v0.8.3 (2026-08-24)

### Bug Fixes

- Stop reindex from staging the whole channel on local disk
  ([#21](https://github.com/Krande/conda-server/pull/21),
  [`c88cfb4`](https://github.com/Krande/conda-server/commit/c88cfb4d7a51cabd0577c29d2ef5003a82a9639e))

### Chores

- Cover the legacy .tar.bz2 capture path end to end
  ([#20](https://github.com/Krande/conda-server/pull/20),
  [`50e0717`](https://github.com/Krande/conda-server/commit/50e07174263b1c00209b45d8c2fb1998f19af830))


## v0.8.2 (2026-08-23)

### Bug Fixes

- Capture info/about.json only for the version that is rendered
  ([#19](https://github.com/Krande/conda-server/pull/19),
  [`abe7efb`](https://github.com/Krande/conda-server/commit/abe7efb5adc204a6d2bb31fd36084d670c5a6c1d))


## v0.8.1 (2026-08-23)

### Bug Fixes

- Read info/about.json through ranged storage reads
  ([#18](https://github.com/Krande/conda-server/pull/18),
  [`368d404`](https://github.com/Krande/conda-server/commit/368d4043e5c66eef4dd31a81352703107d5074e9))


## v0.8.0 (2026-08-23)

### Features

- Backfill info/about.json metadata for already-indexed versions
  ([#17](https://github.com/Krande/conda-server/pull/17),
  [`a5e020a`](https://github.com/Krande/conda-server/commit/a5e020a12583c392a0beed4f461b632721f63346))


## v0.7.0 (2026-08-22)

### Features

- Read info/about.json so package pages can show links
  ([`6c2dc13`](https://github.com/Krande/conda-server/commit/6c2dc13e103ff4d955d95a578b8710488541ec4e))


## v0.6.1 (2026-08-22)

### Chores

- **helm**: Use a neutral storage-account example
  ([`030d4c0`](https://github.com/Krande/conda-server/commit/030d4c0b330723d2d7b3ee77622d6f3aa94edc9a))


## v0.6.0 (2026-08-22)

### Bug Fixes

- Show the newest version, not the newest row, in recent uploads
  ([`0894ae2`](https://github.com/Krande/conda-server/commit/0894ae2ad911cc22ab130bd7af64c7728225fcab))

### Features

- Drop the conda-forge link from the package header
  ([`587dec5`](https://github.com/Krande/conda-server/commit/587dec5299e05a330d676dbfcedbb100d7e45b78))


## v0.5.1 (2026-08-21)

### Bug Fixes

- Order package versions by conda version, add sortable columns
  ([`ee159ae`](https://github.com/Krande/conda-server/commit/ee159ae902affe3f77e604668d227e08792af145))

### Chores

- Drop remnant action_config.toml (deputy uses deputy.toml)
  ([`13eaa5d`](https://github.com/Krande/conda-server/commit/13eaa5d210738c403da03fe1770d5df7793930bc))


## v0.5.0 (2026-08-21)

### Chores

- Satisfy ruff format + UP017 in recent-uploads test
  ([`93a9825`](https://github.com/Krande/conda-server/commit/93a9825e03281e059711ba3db433c401042a24fa))

### Features

- Replace redundant channels card with recent uploads on home
  ([`eb7b5c7`](https://github.com/Krande/conda-server/commit/eb7b5c71d008b10a58d9347eea6f093d8abea5d1))


## v0.4.0 (2026-08-20)

### Features

- Actionable CORS hint when browser "Show files" fetch is blocked
  ([`fac6ce9`](https://github.com/Krande/conda-server/commit/fac6ce9bcea57dbd971ebfdc299da52b417fc0dc))


## v0.3.0 (2026-08-20)

### Features

- **helm**: Add Azure Blob CORS Job for the "Show files" fetch
  ([`391a7d7`](https://github.com/Krande/conda-server/commit/391a7d72691d70b799ec626344a7153c053d7146))


## v0.2.1 (2026-08-20)

### Bug Fixes

- Collapse grid-item min-width so mobile Home stops overflowing
  ([`ad5af17`](https://github.com/Krande/conda-server/commit/ad5af17c4bbce9b9e5e5332a2d21638c2f5327af))

- Force fresh frontend build per commit + checkout exact SHA
  ([`b63f4b9`](https://github.com/Krande/conda-server/commit/b63f4b98dfa8526049b16bc89899a88a366cc78f))

- **frontend**: Stop mobile horizontal overflow on Home and Channels
  ([`2ff936e`](https://github.com/Krande/conda-server/commit/2ff936e997ac954fdc46f6de1cdaf2c12913f48e))


## v0.2.0 (2026-08-19)

### Features

- **frontend**: Amber favicon + restructured channel page
  ([`b518b19`](https://github.com/Krande/conda-server/commit/b518b196ff8391c25844aa1ba21510b5a8ecf83f))


## v0.1.0 (2026-08-18)

### Chores

- **frontend**: Add ESLint 9 flat config so the lint task runs
  ([`1d6453c`](https://github.com/Krande/conda-server/commit/1d6453cfda8460ecdc729e5ab526c2ece1b10b1f))

### Features

- **frontend**: Palette-aware theming foundation + refreshed chrome
  ([`4f25140`](https://github.com/Krande/conda-server/commit/4f25140d623c19dc81820a62470304d3d2f936d7))

- **frontend**: Redesign pages + admin Add-channel on Channels
  ([`f8ffe19`](https://github.com/Krande/conda-server/commit/f8ffe1954b732310b9697555b2ae4bc0d95e6ee4))


## v0.0.1 (2026-08-18)

### Bug Fixes

- **ci**: Stop semantic-release from blanking the PR-review sticky comment
  ([`eae73b0`](https://github.com/Krande/conda-server/commit/eae73b06e8c45dd566be3ac537889823340b7880))
