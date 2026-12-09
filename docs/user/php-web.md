# PHP, Symfony and web projects

Untitled 3000 colours and understands the files of a PHP / Symfony or Node project: PHP,
Twig, JavaScript, TypeScript, CSS, SCSS, Less, HTML, JSON, YAML, XML and `.env` files. Code
intelligence (completion, problems, hover, go to definition, references, rename,
formatting) comes from language servers you install once; see
[Code intelligence](language-servers.md) for what they do in the editor.

## Files and colours

| Syntax | Files |
|---|---|
| PHP | `*.php`, `*.phtml`, `*.phpt` — HTML outside `<?php … ?>`, PHP inside |
| JavaScript | `*.js`, `*.mjs`, `*.cjs`, `*.jsx` |
| TypeScript | `*.ts`, `*.mts`, `*.cts`, `*.tsx` |
| CSS / SCSS / Less | `*.css` / `*.scss` / `*.less` (SCSS and Less: variables, nesting, `//` comments) |
| Dotenv | `.env`, `.env.local`, `.env.test`, `.env.dist` …, `*.env` |
| JSON | also `composer.lock`, `symfony.lock`, `.prettierrc`, `.eslintrc`, `*.json5` |
| YAML | also `phpstan.neon` (NEON) |
| XML | also `phpunit.xml.dist`, `*.xlf` / `*.xliff` (translations) |

*Toggle Comment* uses `//` in PHP, JavaScript, TypeScript, SCSS and Less, `{# … #}` in Twig
and `#` in `.env` files. Another file name can be mapped with `files.associations`, e.g.
`{"*.tpl": "twig"}`.

## Language servers

| Language | Server (`lsp.servers.<name>`) | Install |
|---|---|---|
| PHP | `intelephense` | `npm install -g intelephense` |
| PHP (alternative, off) | `phpactor` | `composer global require phpactor/phpactor` |
| JavaScript, TypeScript | `typescript` (TypeScript 7's `tsc --lsp`) | `npm install --save-dev typescript` in the project |
| JavaScript, TypeScript on TypeScript ≤ 6 (off) | `typescript-language-server` | `npm install -g typescript-language-server typescript@6` |
| CSS, SCSS, Less | `css` | `npm install -g vscode-langservers-extracted` |
| HTML | `html` | `npm install -g vscode-langservers-extracted` |
| JSON (off) | `json` | `npm install -g vscode-langservers-extracted` |

All but phpactor run on [Node.js](https://nodejs.org), which must be installed. A server
starts with the first file of its language; until it is installed the status bar says
`… not installed` and *Language Servers…* shows the command to run.

**Where the servers are looked for.** In a [trusted folder](settings.md#trusted-folders)
the project's own copies come first: `node_modules/.bin` (installed with `npm install
--save-dev …`) and `vendor/bin` (`composer require --dev …`), after the project's `.venv`.
Then `PATH`, plus the usual tool folders of an app started from the Dock or a desktop
launcher (`~/.local/bin`, Homebrew, `/usr/local/bin`). A Node installed with nvm is only on
your terminal's `PATH`: start the editor from that terminal (`u3k .`) or set
`lsp.servers.<name>.command` to the full path.

### PHP: intelephense or phpactor

[Intelephense](https://intelephense.com) is on by default: it indexes the project and its
`vendor/` folder and knows the PHP standard library. Its free version covers completion,
problems, hover, go to definition, references and formatting; rename, go to implementation
and some others need a licence key (`"initialization_options": {"licenceKey": "…"}`).
Its settings go under `lsp.servers.intelephense.settings.intelephense`, e.g. the PHP
version of the project:

```jsonc
// .untitled/project.json
{
  "settings": {
    "lsp": {
      "servers": {
        "intelephense": {
          "settings": {"intelephense": {"environment": {"phpVersion": "8.3.0"}}}
        }
      }
    }
  }
}
```

[Phpactor](https://phpactor.readthedocs.io) is free and open source, and also renames. To
use it instead, turn one off and the other on:

```jsonc
"lsp": {
  "servers": {
    "intelephense": {"enabled": false},
    "phpactor": {"enabled": true}
  }
}
```

Phpactor loads the project's Composer autoloader, so it runs code of the project: it is
started only in a [trusted folder](settings.md#trusted-folders) (`"trusted_only": true`;
elsewhere the status message says why it did not start).

### Twig

[Twiggy](https://github.com/moetelo/twiggy) completes variables, filters, functions,
template names and Symfony route names, goes to the definition of templates (`{% extends
'base.html.twig' %}`, `include`, `embed`) and blocks, and shows hover help. To learn a Symfony
app's routes, functions and globals it runs `php bin/console` — only in a trusted folder; in
another folder `twiggy.framework` is set to `"ignore"` and it works from the templates
alone. Settings: `lsp.servers.twiggy.settings.twiggy` (`framework`, `phpExecutable`,
`symfonyConsolePath`).

### JavaScript and TypeScript

The `typescript` server is TypeScript 7's own language server (`tsc --lsp --stdio`), for
`.js` and `.ts` files alike; `tsconfig.json` / `jsconfig.json` decide the rest. It reports
problems only when asked, so the editor asks after each pause in typing
(`"pull_diagnostics": true`). The project's `node_modules/.bin/tsc` comes first, so each
project uses its own TypeScript version.

A project still on **TypeScript 6 or older** (whose `tsc` has no `--lsp`; the status bar then
says `typescript crashed`) uses `typescript-language-server` instead. It runs the project's
own tsserver, so like phpactor it starts only in a trusted folder:

```jsonc
"lsp": {
  "servers": {
    "typescript": {"enabled": false},
    "typescript-language-server": {"enabled": true}
  }
}
```

### CSS, SCSS, Less, HTML and JSON

The `css`, `html` and `json` servers come from the `vscode-langservers-extracted` package.
`css` handles CSS, SCSS and Less (property and value completion, colours, unknown
properties, go to the definition of variables and mixins, formatting); `html` completes tags
and attributes and the CSS / JavaScript inside a page. The `json` server is off by default
(the editor checks its own settings files); turned on, it checks `composer.json`,
`package.json`, `tsconfig.json` … against their schemas, which it downloads.

## Go to definition (Ctrl+click)

Put the caret on a name and press **F12** to open its definition. With
`"editor.ctrl_click": "definition"` in your settings **Ctrl+click** does the same, and
holding Ctrl underlines what is under the mouse (by default Ctrl+click adds a caret). The language server answers first; when it
finds nothing — or is not installed, or still indexing — the editor reads the project's
files itself (`lsp.builtin_definitions`), so this works on a fresh machine too:

| In | Ctrl+click on | Opens |
|---|---|---|
| PHP | a class name (`use` line, `new Foo`, a type, `Foo::class`, an attribute) | the class — found through Composer's autoload (`composer.json` PSR-4, `vendor/composer/autoload_psr4.php`, the class map), also in `vendor/` |
| PHP | `$this->method()`, `$this->property`, `self::CONST`, `parent::x()`, `Foo::create()` | the member, in the class, its parents or its traits |
| PHP | `$repo->find()` | the method of `$repo`'s class when its type is known (a parameter's type, `= new Foo`, `/** @var Foo $repo */`, a typed property, a return type in a chain); otherwise every method of that name in the project, as a list |
| PHP | a variable `$post` | where it first appears in its function (the parameter or the first assignment) |
| Twig, HTML, PHP markup | a class in `class="btn btn-primary"`, an `id="main"` | the CSS / SCSS / Less rule — the page's `<style>` first, then the project's stylesheets (not `node_modules`, `public/build` or minified files); SCSS nesting counts: `.btn { &-primary {} }` defines `.btn-primary` |
| Twig, HTML | a function in `onclick="toggleMenu()"` or in a `<script>` | the JavaScript function (`function x`, `const x = () =>`, methods) |
| SCSS / Sass / Less | `$primary`, `vars.$primary`, `@include button`, `double(…)`, `%placeholder`, `var(--space)`, Less `@color` | the definition: in the file, then in what it `@use`s / `@forward`s / `@import`s (partials `_x.scss`, `index` files, `~package` in `node_modules`), then in the whole project (`-` and `_` in Sass names are the same) |
| SCSS, CSS | the file in `@use '…'`, `@import '…'`, `url(…)` | the file |
| JavaScript / TypeScript | `import … from './x'`, `require('./x')` | the file (extensions and `index` tried) |
| JavaScript / TypeScript | a function or class name | its declaration: the file first, then the project's scripts |

Several definitions (a class defined twice, a method on an unknown receiver) → a list with
a preview.

What a framework adds is answered by plugins: a plugin's definition provider is asked
together with the language server and the targets are merged. For Symfony install the
**Symfony Map** plugin — Ctrl+click then also opens:

| In | Ctrl+click on | Opens |
|---|---|---|
| PHP, Twig | a route name in `path()`, `url()`, `redirectToRoute()`, `generateUrl()`, `->generate()` | the controller action of the route (read from the source, or live from `bin/console` in a trusted folder) |
| PHP, Twig | a template name (`render('blog/show.html.twig')`, `{% extends / include / embed / import %}`, `@Bundle/…`) | the template |
| Twig | a function `{{ area(…) }}`, a filter `{{ x\|price }}`, a test | the method registered for it in the Twig extension (the project first, then `vendor/`) |
| Twig | `ui.badge()` after `{% import … as ui %}`, the name in `{% block body %}` | the macro; the same block in the parent template |
| PHP, Twig | a message key: `'user.form.name'\|trans`, `t('…')`, `$translator->trans('…')`, a form's `'label' => 'user.form.name'` | the key in the translation files (YAML, XLIFF, PHP, JSON), one entry per locale and domain that has it |
| Twig, HTML | `data-controller="hello"`, `data-action="click->hello#greet"`, `stimulus_controller('hello')`, `asset('…')` | the Stimulus controller, its method; the asset's file |

With `"editor.ctrl_click": "definition"`, **Ctrl+Alt+click** adds a caret (on Linux a window
manager may take that click: **Ctrl+Alt+Up / Down** add carets too).

## Debugging

Breakpoints, stepping, the Variables / Watch / Call Stack panes and the Debug Console work
for PHP and Node.js as described in [Debugging](debugging.md). Both debug adapters are part
of the editor: there is nothing to install besides the runtime (and Xdebug for PHP).

### PHP (Xdebug)

PHP needs the **Xdebug 3** extension (`php -v` says "with Xdebug"; `pecl install xdebug`,
`apt install php-xdebug`, on Windows the DLL from xdebug.org). In a project with a
`composer.json`, **F5** offers:

| Name | Does |
|---|---|
| PHP: Current File | runs the active tab's script with `php` and stops at your breakpoints |
| PHP: Listen for Xdebug | waits on port 9003 for PHP to connect: a page in the browser, `bin/console`, PHPUnit, PHP in a container |

*PHP: Current File* needs no configuration: the editor starts `php` with Xdebug switched on
for that run. `php` is taken from `PATH`; another one: setting `debug.php_path`, or
`"runtimeExecutable"` in the configuration.

*PHP: Listen for Xdebug* debugs what something else starts. Tell PHP to connect, in
`php.ini` (or `xdebug.ini`):

```ini
xdebug.mode = debug
xdebug.start_with_request = yes   ; or "trigger" + the XDEBUG_TRIGGER cookie / variable
xdebug.client_port = 9003
```

For a single command the environment is enough:
`XDEBUG_MODE=debug XDEBUG_SESSION=1 php bin/console app:import`. With Symfony's local server,
start it as usual (`symfony server:start`) — it uses the same `php.ini`. Every request is one
entry in the Call Stack pane; the session keeps listening until you stop it (Shift+F5),
which lets a running request finish without the debugger.

**PHP in a container or VM** sees the project under another path, and must be allowed to
reach the editor:

```jsonc
{
  "name": "PHP: Listen for Xdebug (docker)",
  "type": "php",
  "request": "launch",
  "port": 9003,
  "hostname": "0.0.0.0", // every interface, not only this machine
  "pathMappings": {"/var/www/html": "${workspaceFolder}"} // path in the container: here
}
```

and in the container `xdebug.client_host = host.docker.internal` (Linux: add
`extra_hosts: ["host.docker.internal:host-gateway"]` to the service).

Good to know:

- Exception breakpoints (Breakpoints pane): *Errors* (on), *Exceptions* — thrown ones, also
  when they are caught —, *Warnings*, *Notices*, *Deprecations*, *Everything*.
- Conditions are PHP expressions (`$i == 2`), hit counts are `5`, `>= 5`, `== 5` or `% 5`,
  logpoints put expressions in braces: `total is {$total}`.
- Xdebug only listens to the editor while the script is stopped: a breakpoint added while it
  runs takes effect at its next stop (or in the next request), and **Pause** is not
  available — set a breakpoint instead.
- The Debug Console evaluates PHP in the innermost frame; variables of the frame selected in
  the Call Stack are shown in Variables, Watch and on hover.
- More launch keys: `runtimeArgs` (before the script, e.g. `["-dmemory_limit=-1"]`), `args`,
  `cwd`, `env`, `stopOnEntry`, `xdebugSettings` (`max_children`, `max_data`, `max_depth`).

### Node.js

In a project with a `package.json`, **F5** offers:

| Name | Does |
|---|---|
| Node: Current File | runs the active tab's script with `node` |
| Node: Attach (localhost:9229) | connects to a program started with `node --inspect app.js` |

`node` is taken from `PATH`; another one: setting `debug.node_path`, or `"runtimeExecutable"`.
To debug an npm script, start it with the inspector (`node --inspect-brk node_modules/.bin/jest
--runInBand`, `NODE_OPTIONS=--inspect npm run dev`) and attach. Stopping an attached
session only detaches: the program runs on.

```jsonc
{
  "name": "API server",
  "type": "node",
  "request": "launch",
  "program": "${workspaceFolder}/src/server.js",
  "args": ["--port", "3000"],
  "env": {"NODE_ENV": "development"},
  "runtimeArgs": ["--watch-path=src"]
}
```

Good to know:

- Exception breakpoints: *Uncaught exceptions* (on) and *Caught exceptions*.
- Conditions and logpoints are JavaScript (`i == 2`, `total is {total}`); hit counts are not
  available.
- TypeScript that Node runs itself (`node app.ts`, Node 22.18 or newer) is debugged in the
  `.ts` file. Code built by `tsc`, webpack, esbuild … is debugged as the generated
  JavaScript: **source maps are not read** yet, so set breakpoints in the built files.
- The main thread only: worker threads and child processes are not followed. Code in the
  browser is not debugged (use the browser's tools).

## Scripts, formatting, static analysis

- **Scripts.** *Terminal: Run Project Script…* runs the `"scripts"` of `composer.json` and
  `package.json` (`npm run dev`, `composer run-script test` …) in a terminal tab — see
  [Terminal](terminal.md#project-scripts).
- **Formatting and analysis** come as plugins (*Plugins: Browse*): **Prettier** formats
  JavaScript, TypeScript, CSS, SCSS, JSON, HTML, Markdown and YAML, **PHP CS Fixer** formats
  PHP, each by command or on save with the project's own copy of the tool; **PHPStan** shows
  its findings as diagnostics. **Symfony Map** adds routes, templates, console commands and
  the entity diagram.
