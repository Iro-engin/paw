# Redistribution of this source preview

Copyright (c) 2026 Iro-engin. [MITNC-1.0](LICENSE) governs PAW's original
work. The authoritative grant and limits are in the license. PAW is
source-available. The exclusion in section 2 conflicts with criterion 5
of the [Open Source Definition](https://opensource.org/osd).

- Before copying or distributing, check whether you or a recipient
  is an excluded party under section 2(a). This includes Anthropic, PBC,
  its affiliates and parties acting on their behalf as specified there.
- Eligible recipients may use the work commercially under the conditions
  of the license. Keep the copyright, permission notice and section 2
  with copies and substantial portions. Retain the exclusion in derivatives
  and sublicenses. The license also addresses derived datasets, benchmarks
  and trained weights. Include the complete LICENSE to preserve the terms.
- Independent users may choose their own tools for their own non-Anthropic
  purposes under section 2(c). No retention, training or other rights are
  thereby granted to excluded parties.

## Scope and separate licenses

This repository includes PAW source, documentation, configuration examples,
focused tests and build and CI instructions. It references third-party tools.
The source preview and a plain PAW wheel do not bundle those executables,
Python distributions, grammar binaries, models, containers or node_modules.
Do not extend PAW's exclusion to independent third-party components.

The following inventory summarizes the licenses declared by the external
packages in uv.lock. These dependencies are obtained separately.

| Use | Package | License |
|---|---|---|
| Runtime | PyYAML | MIT |
| Optional web index | tree-sitter, tree-sitter-javascript, tree-sitter-typescript | MIT |
| Development | pytest, pluggy, iniconfig | MIT |
| Development | Pygments | BSD-2-Clause |
| Development on Windows | colorama | BSD-3-Clause |
| Development | packaging | Apache-2.0 OR BSD-2-Clause |

Hatchling is a separate build tool. GitHub Actions are referenced by revision
and executed separately. The optional Pi worker runtime is outside this
preview. Retain the [upstream MIT notice](docs/notices/proxy-agent-negotiate.LICENSE)
for proxy-agent-negotiate if including that component.

Before bundling dependencies, review the exact artifacts including any
embedded native code, preserve required notices and attribution, and comply
with each license independently. Recheck any additions to the preview.
This inventory does not clear a prebuilt environment for redistribution.
