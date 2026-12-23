# Changelog

All notable changes to this project will be documented in this file. 

## [2.2.4](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.2.3...v2.2.4) (2026-12-23)


### Bug Fixes

* **ci:** upgrade gh-action-pypi-publish to v1.14.3 ([#198](https://github.com/rudderlabs/rudder-sdk-python/issues/198)) ([bb728c3](https://github.com/rudderlabs/rudder-sdk-python/commit/bb728c3001fca783b136610ea3524d754f76e56f))


### Miscellaneous

* expand loopback http integration tests ([#194](https://github.com/rudderlabs/rudder-sdk-python/issues/194)) ([df286f4](https://github.com/rudderlabs/rudder-sdk-python/commit/df286f4bce921531c20afc3a031b204c529ab98e))
* fail the sonarcloud check when the scan fails ([#197](https://github.com/rudderlabs/rudder-sdk-python/issues/197)) ([ccef663](https://github.com/rudderlabs/rudder-sdk-python/commit/ccef663e15812207e7653e6bd388c517b3194240))

## [2.2.3](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.2.2...v2.2.3) (2026-12-09)


### Bug Fixes

* **deps:** allow python-dateutil 3 and 4 ([#177](https://github.com/rudderlabs/rudder-sdk-python/issues/177)) ([12f28cd](https://github.com/rudderlabs/rudder-sdk-python/commit/12f28cdc75115c7d4e1a3b5db0543326c0d0e7ac))


### Miscellaneous

* enforce minimum unit test coverage ([#192](https://github.com/rudderlabs/rudder-sdk-python/issues/192)) ([b014564](https://github.com/rudderlabs/rudder-sdk-python/commit/b0145645da7cfb80286774c1ab2ca36145c342eb))

## [2.2.2](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.2.1...v2.2.2) (2026-12-03)


### Bug Fixes

* **analytics:** sanitize upload failures and harden shutdown ([#157](https://github.com/rudderlabs/rudder-sdk-python/issues/157)) ([57abe84](https://github.com/rudderlabs/rudder-sdk-python/commit/57abe845eaac61394febbd4a36723c0508c4acbe))
* apply module settings to the default client ([#182](https://github.com/rudderlabs/rudder-sdk-python/issues/182)) ([f58e66b](https://github.com/rudderlabs/rudder-sdk-python/commit/f58e66b8737869b2aee861d27135e92069ef3444))
* identify Python SDK as MIT licensed in package description ([3d6dcf8](https://github.com/rudderlabs/rudder-sdk-python/commit/3d6dcf8448baeabe4e0d824cd8a62592453c7073))
* identify Python SDK as MIT licensed in package description ([d2c0ae4](https://github.com/rudderlabs/rudder-sdk-python/commit/d2c0ae478697d946db3b67f4a63cdcdf58e9da66))
* raise a clear error for unsupported text values ([#181](https://github.com/rudderlabs/rudder-sdk-python/issues/181)) ([e0a30de](https://github.com/rudderlabs/rudder-sdk-python/commit/e0a30de916397aa4d888f87ffbc5a318ad5b33e7))


### Miscellaneous

* analyse the sdk in sonarcloud with test coverage ([#179](https://github.com/rudderlabs/rudder-sdk-python/issues/179)) ([26e6be2](https://github.com/rudderlabs/rudder-sdk-python/commit/26e6be2739d1bc4d4bd6a28956fd102af2c7a99a))
* collect unit test coverage ([#178](https://github.com/rudderlabs/rudder-sdk-python/issues/178)) ([c45d4b3](https://github.com/rudderlabs/rudder-sdk-python/commit/c45d4b3ccb83a911449e0132550bc04f023e33a2))
* **deps:** bump urllib3 from 2.7.0 to 2.8.0 ([#175](https://github.com/rudderlabs/rudder-sdk-python/issues/175)) ([7935ebc](https://github.com/rudderlabs/rudder-sdk-python/commit/7935ebc6362d433173ad807e8705834c648239bf))
* update e2e action pin ([#180](https://github.com/rudderlabs/rudder-sdk-python/issues/180)) ([89cead5](https://github.com/rudderlabs/rudder-sdk-python/commit/89cead52d8d047525c902a87028006d09f69d95c))


### Documentation

* fix README setup and track samples so they run ([4b20ffc](https://github.com/rudderlabs/rudder-sdk-python/commit/4b20ffccece6c7d9d8cfeec0e98f50cb6a19d972))
* fix README setup and track samples so they run [RUD-3540] ([a8c436c](https://github.com/rudderlabs/rudder-sdk-python/commit/a8c436c324d5637ad9208066b53b0e14dba0beab))

## [2.2.1](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.2.0...v2.2.1) (2026-11-05)


### Bug Fixes

* **before-enqueue:** raise no-hook errors from send-fallback validation ([#174](https://github.com/rudderlabs/rudder-sdk-python/issues/174)) ([1691648](https://github.com/rudderlabs/rudder-sdk-python/commit/1691648ecc4b091251715fe283954312ee23bb73))
* **before-enqueue:** validate send-fallback originals like no-hook calls ([#172](https://github.com/rudderlabs/rudder-sdk-python/issues/172)) ([533d734](https://github.com/rudderlabs/rudder-sdk-python/commit/533d7342f919443fe6fba6f35666318485169fae))


### Miscellaneous

* **deps:** bump flake8 from 7.1.1 to 7.4.1 ([#155](https://github.com/rudderlabs/rudder-sdk-python/issues/155)) ([9fad78c](https://github.com/rudderlabs/rudder-sdk-python/commit/9fad78c85dfcb020064a69c4fc38dbe8aa8b8105))
* **deps:** bump idna from 3.15 to 3.20 ([#154](https://github.com/rudderlabs/rudder-sdk-python/issues/154)) ([befef21](https://github.com/rudderlabs/rudder-sdk-python/commit/befef21332d88dfcfd4d43908c7845c182062064))
* **deps:** bump python-dotenv from 1.0.1 to 1.2.3 ([#123](https://github.com/rudderlabs/rudder-sdk-python/issues/123)) ([f9383ee](https://github.com/rudderlabs/rudder-sdk-python/commit/f9383ee84cd9e7ea44d460be4325cb245c14a53b))
* **deps:** bump the pip group across 1 directory with 3 updates ([#142](https://github.com/rudderlabs/rudder-sdk-python/issues/142)) ([a3c6eaa](https://github.com/rudderlabs/rudder-sdk-python/commit/a3c6eaa1266d926297953deb591d635d888d96f1))

## [2.2.0](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.1.9...v2.2.0) (2026-11-04)


### Features

* add before_enqueue hook to drop or edit events before queueing ([#171](https://github.com/rudderlabs/rudder-sdk-python/issues/171)) ([2414850](https://github.com/rudderlabs/rudder-sdk-python/commit/24148501aff8aefa56c641d0aaf2c2bfcd4235ec))


### Miscellaneous

* configure security-focused dependabot updates ([#165](https://github.com/rudderlabs/rudder-sdk-python/issues/165)) ([3ed8d17](https://github.com/rudderlabs/rudder-sdk-python/commit/3ed8d1759db24e90950d4540f3fdbf7a36e0eff5))
* **deps:** bump actions/create-github-app-token from 3.2.0 to 3.3.0 ([#162](https://github.com/rudderlabs/rudder-sdk-python/issues/162)) ([5150274](https://github.com/rudderlabs/rudder-sdk-python/commit/5150274785bf70872f63cc943550dab4b303d1ce))
* **deps:** bump actions/download-artifact from 8.0.1 to 8.0.2 ([#160](https://github.com/rudderlabs/rudder-sdk-python/issues/160)) ([3fcc45f](https://github.com/rudderlabs/rudder-sdk-python/commit/3fcc45f14870ae8190ad2c44831b7c7d695eb8dd))
* **deps:** bump actions/upload-artifact from 7.0.1 to 7.0.2 ([#159](https://github.com/rudderlabs/rudder-sdk-python/issues/159)) ([7299a03](https://github.com/rudderlabs/rudder-sdk-python/commit/7299a031a2bff81694d72b32105b715acc9cb65b))
* **deps:** bump certifi from 2024.8.30 to 2026.10.18 ([#167](https://github.com/rudderlabs/rudder-sdk-python/issues/167)) ([75e6b5a](https://github.com/rudderlabs/rudder-sdk-python/commit/75e6b5af3e72d2bb4b9965560b6dfb5f4b9c943a))
* **deps:** bump reviewdog/action-actionlint from 1.69.1 to 1.80.6 ([#163](https://github.com/rudderlabs/rudder-sdk-python/issues/163)) ([148461c](https://github.com/rudderlabs/rudder-sdk-python/commit/148461c80f2142cccb70bc5528cc8024c6146ffc))
* **deps:** bump step-security/harden-runner from 2.21.1 to 2.22.2 ([#158](https://github.com/rudderlabs/rudder-sdk-python/issues/158)) ([83f0003](https://github.com/rudderlabs/rudder-sdk-python/commit/83f00032fc4e8c3ff1b6966d095448af2504c6e2))
* move self-hosted CI jobs to the org runner scale set ([#152](https://github.com/rudderlabs/rudder-sdk-python/issues/152)) ([835602f](https://github.com/rudderlabs/rudder-sdk-python/commit/835602f8d6901c967d75bb0ff5468d86a023fa0a))
* move the PR title check to check-pr-title v2.0.3 ([#170](https://github.com/rudderlabs/rudder-sdk-python/issues/170)) ([44e1211](https://github.com/rudderlabs/rudder-sdk-python/commit/44e1211acdea0627ed629a001e1502bf8846c899))
* preserve dependabot prs and schedule quarterly pip updates ([#146](https://github.com/rudderlabs/rudder-sdk-python/issues/146)) ([c1bcd67](https://github.com/rudderlabs/rudder-sdk-python/commit/c1bcd67b15c329a24747b636f9b45712e71b14aa))
* **release:** gate python publication notification on exact package e2e ([#166](https://github.com/rudderlabs/rudder-sdk-python/issues/166)) ([322d913](https://github.com/rudderlabs/rudder-sdk-python/commit/322d91358fb7e86bac746e7eba89e1c18f98772c))
* run full live e2e on release prs ([#169](https://github.com/rudderlabs/rudder-sdk-python/issues/169)) ([0c0bcf7](https://github.com/rudderlabs/rudder-sdk-python/commit/0c0bcf72399cf144aa714ff14b3781df8b31e335))
* switch branding images to CDN URLs ([#149](https://github.com/rudderlabs/rudder-sdk-python/issues/149)) ([536022e](https://github.com/rudderlabs/rudder-sdk-python/commit/536022e25991a3fea4b3b93299078470bc935c1a))
* verify published e2e with per-run cleanup ([#168](https://github.com/rudderlabs/rudder-sdk-python/issues/168)) ([8f81528](https://github.com/rudderlabs/rudder-sdk-python/commit/8f815285a416251f9fa67c728178800d490d9e65))

## [2.1.9](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.1.8...v2.1.9) (2026-09-08)


### Bug Fixes

* sdk-5444 support isolated source builds ([#145](https://github.com/rudderlabs/rudder-sdk-python/issues/145)) ([90d2923](https://github.com/rudderlabs/rudder-sdk-python/commit/90d292304cf56a0290bedc4bb0919712beba79f8))


### Miscellaneous

* apply security best practices from step security ([#132](https://github.com/rudderlabs/rudder-sdk-python/issues/132)) ([3fd5869](https://github.com/rudderlabs/rudder-sdk-python/commit/3fd58694378c637f0f40e52c16f50bd38374a8cf))
* **deps:** bump actions/download-artifact from 4.3.0 to 8.0.1 ([#136](https://github.com/rudderlabs/rudder-sdk-python/issues/136)) ([a9dafb5](https://github.com/rudderlabs/rudder-sdk-python/commit/a9dafb558a90d3019ccab5ae0e2a2d0baeb2eb79))
* **deps:** bump actions/stale from 9.1.0 to 11.0.0 ([#121](https://github.com/rudderlabs/rudder-sdk-python/issues/121)) ([954ef33](https://github.com/rudderlabs/rudder-sdk-python/commit/954ef33c8c188804d6d2ede9232d25e7eb7c6ba1))
* **deps:** bump actions/upload-artifact from 4.6.2 to 7.0.1 ([#139](https://github.com/rudderlabs/rudder-sdk-python/issues/139)) ([d6db349](https://github.com/rudderlabs/rudder-sdk-python/commit/d6db34909a1482d72a4013829c46d53ea5edec69))
* **deps:** bump pytest from 8.3.3 to 8.3.5 ([#144](https://github.com/rudderlabs/rudder-sdk-python/issues/144)) ([33bba2a](https://github.com/rudderlabs/rudder-sdk-python/commit/33bba2af2474fb40e2a34ee6b8ddd899b110c5b9))
* **deps:** bump rudderlabs/github-action-check-pr-title from 1.0.11 to 1.0.12 ([#138](https://github.com/rudderlabs/rudder-sdk-python/issues/138)) ([ba06a2f](https://github.com/rudderlabs/rudder-sdk-python/commit/ba06a2fb6d43508d360ce4ff4a2541cb31e12335))
* **deps:** bump step-security/harden-runner from 2.16.0 to 2.21.1 ([#137](https://github.com/rudderlabs/rudder-sdk-python/issues/137)) ([4a0c2ba](https://github.com/rudderlabs/rudder-sdk-python/commit/4a0c2ba7eccad5ce9adb3e2d6e4e12942f85287e))
* **deps:** sdk-5393 update compatible security dependencies ([#140](https://github.com/rudderlabs/rudder-sdk-python/issues/140)) ([e9e92be](https://github.com/rudderlabs/rudder-sdk-python/commit/e9e92be39f3071dcc68dded5dd2ff711c5a554d0))
* sdk-5412 make pr tests network-free ([#133](https://github.com/rudderlabs/rudder-sdk-python/issues/133)) ([d2deb2c](https://github.com/rudderlabs/rudder-sdk-python/commit/d2deb2c6f7ff0711f2536870b8a0857a6608883c))
* validate workflows and package artifacts ([#135](https://github.com/rudderlabs/rudder-sdk-python/issues/135)) ([cd77a56](https://github.com/rudderlabs/rudder-sdk-python/commit/cd77a565b843a395d7b1ae3b7905128386f1161e))

## [2.1.8](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.1.7...v2.1.8) (2026-09-01)


### Bug Fixes

* sdk-5389 validate release version safely ([#130](https://github.com/rudderlabs/rudder-sdk-python/issues/130)) ([0e438b4](https://github.com/rudderlabs/rudder-sdk-python/commit/0e438b434000e887d3bed6540efb67c95e0102af))

## [2.1.7](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.1.6...v2.1.7) (2026-09-01)


### Bug Fixes

* sdk-5389 automate python sdk pypi publishing ([#127](https://github.com/rudderlabs/rudder-sdk-python/issues/127)) ([e3a7cf8](https://github.com/rudderlabs/rudder-sdk-python/commit/e3a7cf8f59bc716b894c8b80fc271469f3b12a50))

## [2.1.6](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.1.5...v2.1.6) (2026-09-01)


### Bug Fixes

* sdk-5295 preserve proxy and public api compatibility ([a700837](https://github.com/rudderlabs/rudder-sdk-python/commit/a700837775955a0700d28ace5784e3118b35dc1d))


### Miscellaneous

* add new branding images to readme ([#124](https://github.com/rudderlabs/rudder-sdk-python/issues/124)) ([0490ef4](https://github.com/rudderlabs/rudder-sdk-python/commit/0490ef4efa82848e9f0432e6e991d3ba81c21bec))
* **codeowners:** set sdk_team as code owners ([#114](https://github.com/rudderlabs/rudder-sdk-python/issues/114)) ([7bab8aa](https://github.com/rudderlabs/rudder-sdk-python/commit/7bab8aa77da97447d532283d6259c6097a0d758f))

## [2.1.5](https://github.com/rudderlabs/rudder-sdk-python/compare/v2.1.4...v2.1.5) (2026-07-06)


### Bug Fixes

* **vuln:** pin and bump action refs (SEC-171) ([9b5402b](https://github.com/rudderlabs/rudder-sdk-python/commit/9b5402b8b1eaa8696e04a35ae44078caa212d498))


### Miscellaneous

* add DeepWiki badge to README.md ([b932c09](https://github.com/rudderlabs/rudder-sdk-python/commit/b932c09b0a795ca946b66d42246093fc5200befc))
* add DeepWiki badge to README.md ([50d2487](https://github.com/rudderlabs/rudder-sdk-python/commit/50d2487698fd98357b87e8a6dd083f4d4ab0dfc0))
* apply security best practices from step security ([8873515](https://github.com/rudderlabs/rudder-sdk-python/commit/8873515a5249f4340d7c6632725d9ffb70cc7c9b))
* apply security best practices from step security ([#56](https://github.com/rudderlabs/rudder-sdk-python/issues/56)) ([8873515](https://github.com/rudderlabs/rudder-sdk-python/commit/8873515a5249f4340d7c6632725d9ffb70cc7c9b))
* apply security best practices from step security ([#59](https://github.com/rudderlabs/rudder-sdk-python/issues/59)) ([3b16a40](https://github.com/rudderlabs/rudder-sdk-python/commit/3b16a4034716c3e7d6095c9c2a32f6dd3fafb575))
* resolve setup.py check warning ([6608273](https://github.com/rudderlabs/rudder-sdk-python/commit/66082737b0e46d88e48b0b153b8d9780101f3108))
* sdk-4991 migrate python sdk to release-please ([de8be0d](https://github.com/rudderlabs/rudder-sdk-python/commit/de8be0ddff397ede0bd9253b207068c195eed956))
* sdk-4991 migrate python sdk to release-please ([e2cbb82](https://github.com/rudderlabs/rudder-sdk-python/commit/e2cbb829e2dff676da60b688ad611585a0b0e13f))
* **vuln:** pin and bump action refs (SEC-171) ([f494a56](https://github.com/rudderlabs/rudder-sdk-python/commit/f494a56c84d8abff61bfd93ef14c4ac7572bf6bf))
* **vuln:** scope workflow permissions to least privilege (SEC-167) ([dd8c29d](https://github.com/rudderlabs/rudder-sdk-python/commit/dd8c29d72e070168a87c7b2e3dae2e96576935bd))
* **vuln:** scope workflow permissions to least privilege (SEC-167) ([4a1e87a](https://github.com/rudderlabs/rudder-sdk-python/commit/4a1e87a95677dcbb8320e6db6ec151fa14484de3))
* **vuln:** zizmor --fix=all findings (SEC-199) ([44c0dac](https://github.com/rudderlabs/rudder-sdk-python/commit/44c0dac2e807ff54f09144b7bd14e9abf853f3eb))
* **vuln:** zizmor --fix=all findings (SEC-199) ([ed592e0](https://github.com/rudderlabs/rudder-sdk-python/commit/ed592e02b02b29db8308c3cd258235e954cafdb8))

## [2.0.0]
## Features
- Update SDK with latest code.
- Update tests with latest dependencies 
## Breaking Changes
- Updated package name to rudderstack.analytics
- Added optional gzip capabilities
- Batch size reduced to 500KB
- Max message size reduced to 32KB
- flush_at is now renamed to upload_size
- flush_interval renamed to upload_interval
- Removed support for python 3.6

## [2.0.1]
## Fixes
- Default gzip value is set to True

## [2.0.2]
## Fixes
- Fixed dataPlaneUrl setter issue [#20](https://github.com/rudderlabs/rudder-sdk-python/issues/20)

## [2.1.0]
## Fixes
- Fixed versions of dependencies. Moved to use flexible depencencies.
- Updated License

## [2.1.1]
## Fixes
- Fixed versions of dotenv dependency. Moved to use a higher upper limit (2.0.0)
- Updated License
