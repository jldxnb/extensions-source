# Keiyoushi Extensions

> **个人 fork 说明**
>
> 本仓库默认分支 `personal`，只维护并发布“禁漫天堂”（`src/zh/jinmantiantang`）一个扩展，
> 并把它在 fork 上的构建/发布收在本仓库的 CI 里（账号密码登录为上游自带能力）。
> `main` 仅镜像上游官方代码，`repo` 仅保存构建产物。
>
> Mihon 扩展仓库地址：
>
> `https://raw.githubusercontent.com/jldxnb/extensions-source/repo/index.min.json`
>
> 分支规则：`main` 只镜像官方，`personal` 承载全部个人修改，`repo` 只保存发布产物。
> `personal` 带一个上游尚未合并的补丁（App API 节点返回 5xx 时自动换节点重试）。
> 版本号不再手工维护：`personal` 的 `versionCode` 始终跟随上游，CI 构建前自动算出发布版本
> （= max(提交值, 上游 + 本地补丁偏移, 线上已发布 + 1)）；是否发布由「产物内容是否变化」决定，
> 上游升版本/改构建 DSL 都不需要人工改版本号。

### Build status

| Build |
|---|
| [![Build jinmantiantang](https://github.com/jldxnb/extensions-source/actions/workflows/build-jinmantiantang.yml/badge.svg?branch=personal)](https://github.com/jldxnb/extensions-source/actions/workflows/build-jinmantiantang.yml) |

## Usage

* 本 fork 的仓库地址：
  `https://raw.githubusercontent.com/jldxnb/extensions-source/repo/index.min.json`
* 以下 Requests / Contributing / License 章节保留上游原文，作为源码与贡献规范参考。

## Requests

To request a new source or bug fix, [create an issue](https://github.com/keiyoushi/extensions-source/issues/new/choose).

Please note that creating an issue does not mean that the source will be added or fixed in a timely
fashion, because the work is volunteer-based. Some sources may also be impossible to do or prohibitively
difficult to maintain.

If you would like to see a request fulfilled and have the necessary skills to do so, consider contributing!
Issues are up-for-grabs for any developer if there is no assigned user already.

## Contributing

Contributions are welcome!

Check out the repo's [issue backlog](https://github.com/keiyoushi/extensions-source/issues) for source requests and bug reports.

## License

    Copyright 2015 Javier Tomás

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.

## Disclaimer

This project does not have any affiliation with the content providers available.

This project is not affiliated with Mihon/Tachiyomi. Don't ask for help about these extensions at the
official support means of Mihon/Tachiyomi. All credits to the codebase goes to the original contributors.
