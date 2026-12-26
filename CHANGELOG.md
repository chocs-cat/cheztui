# Changelog

## [0.2.3](https://github.com/johnfoland/cheztui/compare/v0.2.2...v0.2.3) (2026-12-26)


### Bug Fixes

* **cli:** leave no decrypted contents when an encrypted edit is stopped ([#162](https://github.com/johnfoland/cheztui/issues/162)) ([bb24d61](https://github.com/johnfoland/cheztui/commit/bb24d6104f81c9c23e0b2ad04a92898e0467c200)), refs [#154](https://github.com/johnfoland/cheztui/issues/154)
* **cli:** never report a finished write as nothing written ([#158](https://github.com/johnfoland/cheztui/issues/158)) ([b23acbb](https://github.com/johnfoland/cheztui/commit/b23acbbf7d5520b4acb75926d841371e94df3ad9)), refs [#152](https://github.com/johnfoland/cheztui/issues/152) [#153](https://github.com/johnfoland/cheztui/issues/153)
* refuse an exact or a scripted edit that went out of date before it ran ([#165](https://github.com/johnfoland/cheztui/issues/165)) ([d55edc7](https://github.com/johnfoland/cheztui/commit/d55edc77c27a0e8d243abbeca1e2e48f2f9effa2)), refs [#148](https://github.com/johnfoland/cheztui/issues/148)

## [0.2.2](https://github.com/johnfoland/cheztui/compare/v0.2.1...v0.2.2) (2026-12-26)


### Bug Fixes

* **chezmoi:** refuse a write that would stop half done while another chezmoi write runs ([#146](https://github.com/johnfoland/cheztui/issues/146)) ([57ff168](https://github.com/johnfoland/cheztui/commit/57ff168324fa78fdcde5aa889e47dbfaa1f48489)), refs [#141](https://github.com/johnfoland/cheztui/issues/141)
* **cli:** let a running write finish on Ctrl-C, and say what a second one leaves ([#151](https://github.com/johnfoland/cheztui/issues/151)) ([a9b36a8](https://github.com/johnfoland/cheztui/commit/a9b36a8e86a2fea62ba567bf90f2d759e6a11d16)), refs [#131](https://github.com/johnfoland/cheztui/issues/131)

## [0.2.1](https://github.com/chocs-cat/cheztui/compare/v0.2.0...v0.2.1) (2026-12-25)


### Bug Fixes

* **chezmoi:** wait for a running chezmoi write instead of failing on its lock ([#139](https://github.com/chocs-cat/cheztui/issues/139)) ([0f9b88b](https://github.com/chocs-cat/cheztui/commit/0f9b88bdff69c1cd961baec77e2154eabdd21c91))

## [0.2.0](https://github.com/chocs-cat/cheztui/compare/v0.1.2...v0.2.0) (2026-12-24)


### Features

* **adopt:** find unmanaged files and add or ignore them ([#107](https://github.com/chocs-cat/cheztui/issues/107)) ([d959acf](https://github.com/chocs-cat/cheztui/commit/d959acf10a7a9d88b3ab6606117a0661cb2e7007)), refs [#81](https://github.com/chocs-cat/cheztui/issues/81)
* **adopt:** list and remove ignore rules, and delete files on every machine ([#115](https://github.com/chocs-cat/cheztui/issues/115)) ([5ec9e57](https://github.com/chocs-cat/cheztui/commit/5ec9e57e752c05c43d16b97e54d6dba8d557d267))
* **files:** change attributes and destroy entries from the Files view ([#96](https://github.com/chocs-cat/cheztui/issues/96)) ([869c1b3](https://github.com/chocs-cat/cheztui/commit/869c1b36419b7876895ae1ef188aa9c42450622c))
* **files:** edit chezmoi's special files and ignore entries from the Files view ([#103](https://github.com/chocs-cat/cheztui/issues/103)) ([896ec3b](https://github.com/chocs-cat/cheztui/commit/896ec3b97ccbb07156ace1d35792e56339be0d09))
* list every managed file with cheztui files and the Files view ([#91](https://github.com/chocs-cat/cheztui/issues/91)) ([15bd4cc](https://github.com/chocs-cat/cheztui/commit/15bd4cc962b13e4322930f95550efd8f0ccb7e1c))


### Bug Fixes

* **chezmoi:** report a failed read when others are still starting ([#125](https://github.com/chocs-cat/cheztui/issues/125)) ([12b2d8b](https://github.com/chocs-cat/cheztui/commit/12b2d8bab4c54ccdb051d3db26cc0d95c61284e4)), refs [#93](https://github.com/chocs-cat/cheztui/issues/93)
* **files:** don't set exact on a directory holding a pipe or socket ([#128](https://github.com/chocs-cat/cheztui/issues/128)) ([72cefc2](https://github.com/chocs-cat/cheztui/commit/72cefc242146982b7fbce04e25a12bfdb7422d30)), refs [#109](https://github.com/chocs-cat/cheztui/issues/109)
* leave deletions unticked in apply-all and externals out of a directory forget ([#86](https://github.com/chocs-cat/cheztui/issues/86)) ([1023b4e](https://github.com/chocs-cat/cheztui/commit/1023b4e8cf571efadc16b3f10bbfc14835dc221f)), refs [#24](https://github.com/chocs-cat/cheztui/issues/24)
* **secrets:** mask chezmoi:modify-template files that call a password manager ([#122](https://github.com/chocs-cat/cheztui/issues/122)) ([dabc37a](https://github.com/chocs-cat/cheztui/commit/dabc37aed39ec9adefcc7194259b8aabe2fe37fa)), refs [#120](https://github.com/chocs-cat/cheztui/issues/120)
* **secrets:** mask template scripts that call a password manager whole ([#119](https://github.com/chocs-cat/cheztui/issues/119)) ([86a0f16](https://github.com/chocs-cat/cheztui/commit/86a0f16cdca766b952fb87897181d26843afae21)), refs [#98](https://github.com/chocs-cat/cheztui/issues/98)
* **tui:** let a running write finish before quitting ([#130](https://github.com/chocs-cat/cheztui/issues/130)) ([7fea175](https://github.com/chocs-cat/cheztui/commit/7fea1756393718468782bc8c1ef3dad1e82f4c5d)), refs [#127](https://github.com/chocs-cat/cheztui/issues/127) [#126](https://github.com/chocs-cat/cheztui/issues/126)
* **tui:** preview a write whose rows were all left out ([#82](https://github.com/chocs-cat/cheztui/issues/82)) ([4500ba9](https://github.com/chocs-cat/cheztui/commit/4500ba95a0b21e2a9b85a3fc2aa70627ed632278)), refs [#44](https://github.com/chocs-cat/cheztui/issues/44)

## [0.1.2](https://github.com/chocs-cat/cheztui/compare/v0.1.1...v0.1.2) (2026-12-18)


### Bug Fixes

* **cli:** exit 3 when edit or add can't read git ([#70](https://github.com/chocs-cat/cheztui/issues/70)) ([499f6b4](https://github.com/chocs-cat/cheztui/commit/499f6b401ef1b6756d0afff8a71a394275c002c3)), refs [#30](https://github.com/chocs-cat/cheztui/issues/30)

## [0.1.1](https://github.com/chocs-cat/cheztui/compare/v0.1.0...v0.1.1) (2026-10-20)


### Bug Fixes

* split diffs at newlines alone, so masking and edit's hunks match git ([#57](https://github.com/chocs-cat/cheztui/issues/57)) ([b017194](https://github.com/chocs-cat/cheztui/commit/b0171940fbc3daf525286520f977733a3649a9e1)), closes [#27](https://github.com/chocs-cat/cheztui/issues/27) [#55](https://github.com/chocs-cat/cheztui/issues/55) [#53](https://github.com/chocs-cat/cheztui/issues/53) [#45](https://github.com/chocs-cat/cheztui/issues/45)

## 0.1.0 (2026-10-14)


### Features

* **cli:** add cheztui status and verify ([#16](https://github.com/chocs-cat/cheztui/issues/16)) ([1a784cc](https://github.com/chocs-cat/cheztui/commit/1a784ccfbbf71cb92039505e7e1672776cc928aa)), closes [#11](https://github.com/chocs-cat/cheztui/issues/11) [#13](https://github.com/chocs-cat/cheztui/issues/13)
* **cli:** add scripted edit and add commands ([#26](https://github.com/chocs-cat/cheztui/issues/26)) ([4f80943](https://github.com/chocs-cat/cheztui/commit/4f80943614237b682cf869ad79b9371bbc23f96d)), closes [#23](https://github.com/chocs-cat/cheztui/issues/23)
* **skill:** teach agents to edit dotfiles through cheztui ([#52](https://github.com/chocs-cat/cheztui/issues/52)) ([5088b90](https://github.com/chocs-cat/cheztui/commit/5088b9011c15b40051a3ba5106fb0b0878801e97)), closes [#36](https://github.com/chocs-cat/cheztui/issues/36)
* **tui:** add the app frame ([#29](https://github.com/chocs-cat/cheztui/issues/29)) ([e565ca3](https://github.com/chocs-cat/cheztui/commit/e565ca3ae8bed29ce821af2526fa99c915deb069))
* **tui:** refresh on file changes ([#48](https://github.com/chocs-cat/cheztui/issues/48)) ([eebc432](https://github.com/chocs-cat/cheztui/commit/eebc432c0eece13b3a9c8b046e6cbaeb08fbf006))
* **tui:** run drift fixes through a preview ([#42](https://github.com/chocs-cat/cheztui/issues/42)) ([22774ba](https://github.com/chocs-cat/cheztui/commit/22774ba1bfbfae87436d347f399f3066183cbe25)), closes [#40](https://github.com/chocs-cat/cheztui/issues/40)
* **tui:** show drift rows and masked diffs ([#37](https://github.com/chocs-cat/cheztui/issues/37)) ([8de35fd](https://github.com/chocs-cat/cheztui/commit/8de35fd5431b2f605f6b64ecc8308a2e07c680b0)), closes [#31](https://github.com/chocs-cat/cheztui/issues/31) [#32](https://github.com/chocs-cat/cheztui/issues/32)
