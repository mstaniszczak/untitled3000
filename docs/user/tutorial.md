# A tour of Untitled 3000

Welcome! This tour takes about an hour (less if you skip the optional parts) and shows the
editor's best tricks on a small, real Django app called **Bookshelf**: finding your way
around, editing with several cursors, code intelligence, git, the debugger, the terminal,
Docker, Claude Code, Markdown and settings.

Do every step in order — later steps build on earlier ones (you will commit the changes you
make in the first half, and debug the code you renamed). Every step says which keys to press
and what you should see.

Keys are written for Windows and Linux. On macOS, Ctrl is usually Cmd — see
[Keys on macOS](install.md#keys-on-macos).

## What you need

- **Untitled 3000** ([Installing and updating](install.md)).
- **Python 3.12 or newer** on your computer, for the project's virtual environment (the
  editor brings its own Python, but your project needs one with Django installed). If you use
  [uv](https://docs.astral.sh/uv/), that is enough.
- **git** — the Windows installer of the editor brings its own; on Linux and macOS use your
  system's.
- Optional: **Docker Desktop** (or Docker Engine with Compose v2) for [Docker](#9-docker),
  **Claude Code** for [Claude Code](#10-claude-code), `gh` / `glab` for
  [code review](#11-code-review).

You can keep this page open while you work: **Help ▸ Tutorial** shows it inside the editor,
in the *Documentation* tab.

## 1. Create the tutorial project

1. In the menu, choose **Help ▸ Create Tutorial Project…**.
2. A folder dialog opens, titled *Where should the tutorial project go?*, in your
   *Documents* folder. Click **Select Folder** (or pick another folder first; on Linux and
   macOS the button may be called *Open* or *Choose*).
3. The editor creates a new folder **`bookshelf`** inside it (`bookshelf-2` if `bookshelf`
   already exists), copies the project there, gives it a short git history (three commits by
   *Tutorial Author*) and opens it as the project. The status bar says *Created the tutorial
   project in …*, and this tutorial opens in the *Documentation* tab.

On the left you now see the **Files** pane with `bookshelf` at the top, and below it the
**Outline** pane.

### Give the project a virtual environment

The code intelligence and the debugger need Django, so install the project's packages into a
virtual environment `.venv` in the project folder (the editor finds `.venv` by itself):

1. Press **Ctrl+`** (the backtick key, left of 1 on US keyboards). The **Terminal** pane
   opens at the bottom, with
   PowerShell (on Linux and macOS: your shell) in the `bookshelf` folder.
2. Type these two lines, each followed by Enter, and wait until the second one is done (about
   a minute):

   ```
   python -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   ```

   Windows says `python` is not found? Use `py` instead of `python` in the first line.
   On Linux and macOS: `python3 -m venv .venv`, then
   `.venv/bin/python -m pip install -r requirements.txt`. With uv, just `uv sync`.
3. Press **Ctrl+`** again: the Terminal pane hides and you are back in the editor.

The `.venv` folder appears greyed out in the Files pane: it is ignored by the project's
`.gitignore`. (If you opened a Python file before the install finished, run **LSP: Restart
Language Servers** from the command palette — see below — so they see Django.)

## 2. Find your way around

### The Files pane and the Outline

In the Files pane, click **›** next to `books`, then double-click **`models.py`**. The file
opens in a tab, and the Outline pane lists its classes and their fields: `Author`, `Book`,
each with its `Meta` and methods. Click **`Book`** in the Outline: the editor jumps to
`class Book`.

![The Bookshelf project in the editor: the Files pane with the books, config and tests folders, the Outline pane listing Author and Book with their fields, books/models.py open in the editor, the minimap on the right and the status bar at the bottom showing LSP: ready](images/tutorial-project.png)

The status bar at the bottom shows the caret's line and column, the indentation, the
encoding, the line endings, the syntax, the language servers (*LSP: ready*, then
*LSP: basedpyright, ruff*) and the git branch (*main*).

### Goto Anything (Ctrl+P)

Goto Anything opens files, lines and symbols by typing a few letters:

1. Press **Ctrl+P** and type **`views`**. `books/views.py` is highlighted, and the editor
   already shows it in a preview tab. Press **Enter** to open it for real.
2. Press **Ctrl+P** and type **`pricing:11`**, then **Enter**: `books/pricing.py` opens
   with the caret on line 11, `def format_price`.
3. Click the **models.py** tab. Press **Ctrl+P** and type **`@`**: the list shows every
   class, field and method of the file. Type **`price`**: only `Book.price_cents` is left.
   Press **Enter** to jump there. (**Ctrl+R** opens this `@` list directly.)

![Goto Anything after typing @ in models.py: a list of the file's symbols — Author, Author.name, Author.born, Author.Meta, Author.__str__, Book, Book.title and more — each with its kind on the right](images/tutorial-goto-symbol.png)

**Esc** closes Goto Anything and puts you back where you were.

### The command palette (Ctrl+Shift+P)

Everything the editor can do is a command with a name. Press **Ctrl+Shift+P**, type
**`tog mini`** and press **Enter** on *View: Toggle Minimap Pane*: the minimap on the right
disappears. Do it again to bring it back. The palette shows each command's shortcut on the
right, and the commands you used recently come first.

## 3. Edit with several cursors

### Ctrl+D: select the next occurrence

You will rename the parameter `cents` of `with_vat` to `net` — in two places at once.

1. Press **Ctrl+P**, type **`pricing`**, press **Enter**.
2. On line 6, `def with_vat(cents: int, rate: float = VAT_RATE) -> int:`, click into the
   word **`cents`**.
3. Press **Ctrl+D**: the word is selected.
4. Press **Ctrl+D** once more: the `cents` on line 8 (`return round(cents * (1 + rate))`)
   is selected too. Now there are two selections.

   ![books/pricing.py with two selections of the word cents: in the parameter list of with_vat on line 6 and in its return line, line 8; the cents of format_price below are not selected](images/tutorial-multi-cursor.png)

   Pressed it a third time? That added the `cents` of `format_price` on line 11 — press
   **Ctrl+U** to take that step back.
5. Type **`net`**. Both places change at the same time.
6. Press **Esc** to go back to a single caret, and **Ctrl+S** to save.

Some more ways to get several cursors (try them, then press **Esc** and **Ctrl+Z** to undo):

- **Alt+F3** selects every occurrence of the word under the caret in the file at once.
- **Ctrl+Alt+Down** (or **Alt+Shift+Down**) adds a caret on the next line.
- **Alt+drag** with the mouse selects a column (a rectangle).

### Find in Files (Ctrl+Shift+F)

Where is `with_vat` used?

1. Press **Ctrl+Shift+F**. The find panel opens below the editor with two fields.
2. Type **`with_vat`** into the upper field and press **Enter**. The lower field (*Where*)
   stays empty: that means the whole project.
3. The **Find Results** pane opens at the bottom with every line that contains
   `with_vat`, grouped by file, the matches highlighted: three lines of `books/views.py`,
   three of `tests/test_pricing.py` and one of `books/pricing.py`.

![The find panel with the query with_vat and an empty Where field; below it the Find Results pane listing the matching lines grouped by file — books/views.py, books/pricing.py, tests/test_pricing.py — with the matches highlighted](images/tutorial-find-in-files.png)

Double-click a result (or press **F4** for the next one, **Shift+F4** for the previous one)
to open the file at that line. **Esc** closes the find panel; close the Find Results pane
with the **×** in its title bar.

## 4. Code intelligence

Two language servers work in the background: **basedpyright** (types, completion, go to
definition, rename) and **ruff** (lint warnings and fixes). Because the project's `.venv`
has Django and its type stubs, they know Django too.

### Completion

1. Press **Ctrl+P**, type **`views`**, press **Enter**.
2. Click at the very end of line 16, `price = format_price(with_vat(book.price_cents))`,
   and press **Enter**. The new line keeps the indentation.
3. Type **`book.`** (with the dot). A list opens with what a `Book` has: its fields
   (`author`, `title`, `price_cents` …), its methods (`get_absolute_url`) and what Django
   adds (`save`, `delete`, `DoesNotExist` …). The box at the bottom of the list shows the
   documentation of the highlighted entry.

   ![Completion after typing book. in books/views.py: a list with Meta, author, get_absolute_url, in_stock, price_cents, published, title, DoesNotExist and more, with kind icons; a documentation box at the bottom](images/tutorial-completion.png)

4. **↑ / ↓** move in the list, **Enter** or **Tab** inserts, **Esc** closes it. Press
   **Esc**, then **Ctrl+Z** until the line you added is gone and the tab no longer shows
   **●**. (**Ctrl+Space** asks for the list at any time.)

### Hover and go to definition

1. On line 10, `rows = [(book, format_price(with_vat(book.price_cents))) …`, rest the mouse
   pointer on **`with_vat`** (or click into it and press **Ctrl+K, Ctrl+I**). A tip shows
   its signature — with the parameter **`net`** you renamed in step 3 — and its docstring.

   ![The hover tip of with_vat in books/views.py: def with_vat(net: int, rate: float = VAT_RATE) -> int and the docstring "The gross price: the net price plus VAT, rounded to the nearest cent."](images/tutorial-hover.png)

2. With the caret in `with_vat`, press **F12** (*Go to Definition*): `books/pricing.py`
   comes to the front at `def with_vat`. Click the **views.py** tab to go back.
3. Press **Shift+F12** (*Find References*) on `with_vat`: a list of every use, previewed as
   you move through it with ↑ / ↓. **Esc** closes it.

### Problems and a ruff quick fix

On line 1 of `views.py`, `from django.http import HttpResponse`, the word `HttpResponse` is
underlined, and a dot sits in the gutter left of it: ruff reports that it is imported but
never used.

1. Press **Ctrl+K, Ctrl+E**: the **Problems** pane at the bottom lists it (and any other
   problem of the project). Double-click the row to go to the line. Press **Ctrl+K, Ctrl+E**
   again to hide the pane.
2. Click into the word **`HttpResponse`** on line 1 and press **Ctrl+.** (*Code
   Actions*). A list of fixes opens; the first is **Ruff (F401): Remove unused import:
   `django.http.HttpResponse`**.

   ![The code actions for the unused import on line 1 of books/views.py: Ruff (F401): Remove unused import: `django.http.HttpResponse` (highlighted), then ignoring or disabling the warning, fixing all auto-fixable problems and organizing the imports](images/tutorial-code-action.png)

3. Press **Enter**. The import line is gone, and every line below moved up by one. Press
   **Ctrl+S**.

### Rename a function everywhere (F2)

`with_vat` returns the gross price, so `gross_price` is a better name. Rename it in every
file at once:

1. In `views.py`, click into **`with_vat`** on line 9 (`rows = …`).
2. Press **F2**. A dialog *Rename Symbol* asks for the *New name*; `with_vat` is filled in.
   Replace it with **`gross_price`** and press **Enter**.
3. The status bar says *Renamed to gross_price in 3 file(s)*: `books/views.py`,
   `books/pricing.py` and `tests/test_pricing.py` (the import and the call — the test's own
   name, `test_with_vat`, is a different symbol and stays). Open tabs change as one undo
   step each and are not saved yet (● on their tab); files that were not open are changed on
   disk.
4. Press **Ctrl+Alt+S** (*Save All*).

## 5. Git

The project is a git repository, and you have changed three files. The Files pane shows
them in yellow (modified).

1. Press **Ctrl+Shift+G**. The **Changes** pane opens on the left. Under *Changes* it lists
   `books/pricing.py`, `books/views.py` and `tests/test_pricing.py`, each with an **M**.
   Click **›** next to a file to see its changed lines (green `+`, red `-`).
2. Look at the `views.py` tab: a **blue bar** left of every changed line and a small **red
   arrow** at the top, where the import was deleted. **Alt+F5** jumps to the next change.
3. Click line 15 (`price = format_price(gross_price(book.price_cents))`) and wait a
   moment: after the end of the line, the **inline blame** says *You · not committed yet*.
   On a line you did not change it names the commit's author (*Tutorial Author*), when, and
   the commit message.
4. In the Changes pane, click **`books/pricing.py`** and press **Space**: it moves up to
   *Staged Changes*. (In the editor, **Ctrl+K, Ctrl+S** stages the change at the caret; the
   file must be saved.)

   ![The Changes pane below the Files pane: books/pricing.py under Staged Changes, books/views.py and tests/test_pricing.py under Changes, the commit message box at the bottom; on the right books/views.py with blue change bars on lines 4, 9 and 15, a red arrow at line 1 and, after line 15, the inline blame "You · not committed yet"](images/tutorial-git.png)

5. Click the heading **Changes** and press **Space**: the two other files are staged too.
6. Click into the box at the bottom of the pane (*Commit message (Ctrl+Enter to commit)*),
   type **`Rename with_vat to gross_price, drop an unused import`** and press
   **Ctrl+Enter**.

The pane is empty again, the change bars are gone, and the files are white in the Files
pane. **Ctrl+Shift+G** hides the Changes pane. The branch is in the status bar (*main*);
click it to switch or create branches.

## 6. Run and debug

Debug the list page while its test runs:

1. Press **Ctrl+P**, type **`views`**, press **Enter**. Click line 9,
   `rows = [(book, format_price(gross_price(book.price_cents))) for book in books]`, and press
   **F9**. A red dot with a **B** appears left of the line: a breakpoint.
2. Press **Ctrl+P**, type **`test_views`**, press **Enter**: `tests/test_views.py` is the
   active tab.
3. Press **F5**. A list of launch configurations opens. Choose **pytest: Current File** and
   press **Enter**. (The editor remembers the choice: next time F5 starts it directly.)
4. pytest starts, and the program stops at your breakpoint: `views.py` comes to the front,
   line 9 has a yellow arrow and a yellow background, and the debug panes open:
   **Variables** (top right: `books` and `request`), **Watch**, **Call Stack** (`book_list`
   called by `test_list_shows_the_books_in_stock`), **Breakpoints** and **Debug Console**
   (bottom).

   ![The debugger stopped at the breakpoint on line 9 of books/views.py (yellow line): the Variables pane shows books as a QuerySet with "A Wizard of Earthsea" and request as a WSGIRequest for GET /, the Call Stack shows book_list called by test_list_shows_the_books_in_stock, the Breakpoints pane lists views.py:9, and the Debug Console is at the bottom left](images/tutorial-debug.png)

5. Press **F10** (*Step Over*): line 9 runs, and **`rows`** appears in Variables. Click
   **›** next to it to see the list.
6. Click the input line at the bottom of the Debug Console (*Evaluate in the selected
   frame*), type **`rows[0][1]`** and press **Enter**: it prints `'13.64 €'` — 12.99 €
   plus 5 % VAT.
7. Press **F5** (*Continue*). The program stops on line 9 once more: the next test,
   `test_sold_out_books_are_not_listed`, calls the same view. Press **F5** again. The tests
   finish and the debug panes close.
8. Click line 9 and press **F9** to remove the breakpoint.

More: **F11** steps into a call, **Shift+F11** out of it, **Shift+F5** stops. Because the
project has a `manage.py`, the list of configurations also offers **Django: runserver**,
which runs the development server under the debugger. Your own configurations go into
`.untitled/launch.json` (*Debug ▸ Open launch.json*) — see [Debugging](debugging.md).

## 7. The terminal

1. Press **Ctrl+`**. The Terminal pane opens with the PowerShell from step 1 (if you closed
   it, a new one starts in the project folder).
2. Type **`.venv\Scripts\python -m pytest`** (Linux and macOS: `.venv/bin/python -m pytest`)
   and press **Enter**. pytest runs the project's seven tests: `7 passed`.

   ![The Terminal pane with a PowerShell tab: the command .venv\Scripts\python -m pytest, a row of seven dots and the summary 7 passed](images/tutorial-terminal.png)

   (Your prompt shows the whole path of the folder; the picture uses a shorter one.)
3. File paths that a program prints — `tests\test_views.py:20`, a Python traceback's
   `File "…", line 42` — are links: hold **Ctrl** and click one to open the file at that
   line.
4. Click **+** at the right end of the pane's tab bar for another terminal with the default
   profile (**Ctrl+Shift+`** does the same). **▾** next to it lists the profiles:
   PowerShell, WSL, Claude Code, Compose Shell and your own. **✕** kills the shown
   terminal.
5. Press **Ctrl+`** to go back to the editor; the terminals keep running.

Your own profiles (Git Bash, a Python REPL …) go into the settings — see
[Terminal and Claude Code](terminal.md#profiles).

## 8. Markdown preview with diagrams

1. Press **Ctrl+P**, type **`readme`**, press **Enter**.
2. Press **Ctrl+K, Ctrl+V**: the tab switches from *Edit* to **Preview** (the two tabs at
   the bottom of the editor). The table is rendered, and the `mermaid` code block becomes a
   diagram of how a request flows through the app — drawn by the editor itself, nothing is
   loaded from the internet.

   ![The Preview tab of README.md: the heading How a request flows with a Mermaid flowchart (Browser, config/urls.py, books/views.py, then books/models.py with the database, books/pricing.py and books/templates), the Running it section with a code block, and a task list with two ticked items](images/tutorial-markdown.png)

3. Press **Ctrl+K, Ctrl+Shift+V**: **side by side** — the source on the left, the preview
   on the right, scrolling together. Press it again to go back, and **Ctrl+K, Ctrl+V** to
   return to *Edit*.

## 9. Docker

*Optional — needs Docker Desktop (Windows, macOS) or Docker Engine with Compose v2 (Linux),
running.* The project has a `compose.yaml` with two services: **web** (Django) and **db**
(PostgreSQL).

### The Docker pane, logs and a shell

1. In the menu, choose **Docker ▸ Docker Pane**. The Docker pane opens at the bottom; its
   first line names the project, Docker's and Compose's versions. The list shows `db` and
   `web` as *not created*.
2. Click **All ▾**, then **Start All**. The *Output* tab shows `docker compose up -d`: the
   first time, the `web` image is built (a few minutes). Then both services are *running*,
   `db` is *healthy*, and `web` publishes `127.0.0.1:8000→8000`.
3. Right-click **web** and choose **Run Command in Service…**. Type
   **`python manage.py migrate`** and press **Enter**: a terminal tab runs it inside the
   container and stays open, so you can read the output.
4. Open <http://127.0.0.1:8000/> in your browser: the *Bookshelf* page says *No books in
   stock.*
5. Double-click **web** in the list: a **web** tab next to *Output* shows the service's
   live logs, including your browser's `GET /`.

   ![The Docker pane: db running and healthy, web running with the port 127.0.0.1:8000→8000, the buttons Start, Stop, Restart, Rebuild, Pull, Logs and Shell, and the web log tab with the Django development server's output and two GET requests](images/tutorial-docker.png)

6. Open `books/views.py`, click into it, then select **web** in the Docker pane and click
   **Shell**. A terminal tab *web (compose)* opens a shell inside the container — in
   `/app/books`, the folder of the file you are editing, as the container sees it. Type
   `exit` to close it.
7. Press **Ctrl+Shift+P**, type **`run tests in`** and press **Enter** on
   *Docker: Run Tests in Container*: pytest runs inside `web`, this time against PostgreSQL.

### Debugging in the container

1. Choose **Debug ▸ Docker: New Debug Configuration…**, then **Django runserver in a
   container**, then **web**. The editor adds a configuration *Docker: web (Django)* to
   `.untitled/launch.json` and shows the file.
2. Open `books/views.py`, click line 9 (`rows = …`) and press **F9**.
3. Press **F5**. Because `.untitled/launch.json` exists now, the list shows its
   configurations only: choose **Docker: web (Django)**. The editor restarts `web` with
   the debugger inside it (the debug port is published on 127.0.0.1 only) and attaches.
4. Reload <http://127.0.0.1:8000/> in the browser. The editor stops on line 9, exactly
   like in [Run and debug](#6-run-and-debug) — but the code runs in the container. Press
   **F5** to let the page finish loading.
5. Press **Shift+F5**. The editor asks whether to run the service **normally again**:
   choose that, and `web` runs `runserver` without the debugger again. Click line 9 and
   press **F9** to remove the breakpoint.

### Code intelligence from the container

In many Docker projects the packages exist only inside the image — there is no local
`.venv`. Then the language server cannot resolve `from django…` imports, and the editor
offers to help: the status bar and the Docker pane say so, and **Copy Python packages for
code intelligence** in the Docker pane copies the container's packages to a local cache
that basedpyright reads. You have a `.venv`, so you don't need it here; the details are in
[Docker ▸ Language servers and container packages](docker.md#language-servers-and-container-packages).

To stop the containers: **All ▾ ▸ Stop All**.

## 10. Claude Code

*Optional — needs [Claude Code](https://docs.anthropic.com/en/docs/claude-code) installed
and logged in.* The editor does not talk to Anthropic itself: it runs the real `claude`
in its terminal, with your own login, and connects to it locally.

1. Press **Ctrl+Shift+P**, type **`new claude`** and press **Enter** on
   *Terminal: New Claude Code*. Claude Code starts in a terminal tab in the project folder
   and connects to the editor; the right end of the status bar says
   **Claude: connected**. (If Claude Code asks whether you trust the files in this folder,
   answer that in the terminal first.)
2. In `books/views.py`, select the lines of `book_list` (lines 7–10). Claude Code's prompt
   area shows that lines are selected: ask it *"what does this do?"* in the terminal and
   it knows what "this" is.
3. Right-click inside `book_list` and choose **Claude ▸ Explain this**. The editor writes
   one prompt into Claude Code — `@books/views.py#L7-10 Explain what the function
   book_list …` — **and submits it**; the terminal comes to the front with the answer.
   The other entries work the same way: *Where is it used*, *Write tests*, *Refactor*,
   *Document*, and **Ask Claude…** (**Ctrl+Shift+A**) opens a box for your own question.

   ![The editor's right-click menu in books/views.py with the Claude submenu open: Explain this, Where is it used, Write tests, Refactor, Document, Ask Claude… (Ctrl+Shift+A) and Mention Selection in Claude Code](images/tutorial-claude-menu.png)

4. **Review Claude's edits as diffs.** Claude Code starts in *auto* mode (*⏵⏵ auto mode
   on* under its input) and then decides itself which edits need no question. Click into
   the Claude Code terminal and press **Shift+Tab** until that line no longer says *auto*
   or *accept edits*. Now right-click inside `book_list` and choose **Claude ▸ Document**.
   When Claude Code asks for permission to change `views.py`, the editor opens a diff tab
   **✻ [Claude Code] views.py (…) ⧉**: the proposed change, with **Accept** and **Reject**
   on top.

   ![A Claude Code diff tab: the bar "Claude Code proposes to change views.py" with the file's path, +2 -0, Accept and Reject; below it a unified diff adding docstrings to book_list and book_detail](images/tutorial-claude-diff.png)

5. Click **Accept** — Claude Code writes the file and the `views.py` tab reloads — or
   **Reject**, and Claude Code asks what to do instead.
6. Claude Code prints paths such as `books/views.py:9`: **Ctrl+click** one to open it.
   (Claude Code cannot open files in the editor by itself.)

To see everything Claude Code changed in one list, open the **Agent changes** tab of its
terminal; the diffs there fold changes that only touch formatting, mark what you have
reviewed and let you ask the agent about a hunk. More in [Agent changes](agent-changes.md) and
[Review assist](review-assist.md).

More in [Claude Code](claude-code.md) and [Claude actions](claude-actions.md).

## 11. Code review

*Optional — needs `gh` (GitHub) or `glab` (GitLab), logged in, and a repository on GitHub or
GitLab, so not the tutorial project.* In your own repositories the editor shows the pull /
merge request of the current branch in the status bar, lists the open ones in the **Code
Review** pane (with their files and diffs), and puts review comments next to the code they
are about — reply, resolve, apply suggestions, submit a review. A counter in the status bar
(`3 to review`) counts the requests **waiting for your review** in all your repositories.
See [Code review](code-review.md).

## 12. Make it yours: themes and settings

Settings are a JSON file with comments, applied as soon as you save it.

1. Press **Ctrl+Shift+P**, type **`user settings`** and press **Enter** on
   *Preferences: Open User Settings*. The file `settings.jsonc` opens; a new one contains
   only comments and `{ }`.
2. Between `{` and `}`, type **`"theme": "light",`** and press **Ctrl+S**. The editor, the
   panes, the terminal and the Markdown preview switch to the light theme at once. (Scroll
   bars, menus and dialogs follow after a restart.)

   ![The editor in the light theme: books/models.py with dark text on white, the Files and Outline panes in light grey, the status bar at the bottom](images/tutorial-light-theme.png)

3. Change it to **`"theme": "dark",`** and save, if you prefer dark.
4. Now make a mistake on purpose: add the line **`"editor": { "font_sise": 13 },`** and
   save. Nothing breaks — the editor does not know `font_sise`, so it underlines it and
   the **Problems** pane says *`editor.font_sise` is not a setting — did you mean
   `editor.font_size`?*

   ![A settings file with "font_sise": 13 underlined inside "editor"; the Problems pane below lists the warning: `editor.font_sise` is not a setting — did you mean `editor.font_size`? with the source settings (misspelled)](images/tutorial-settings.png)

5. Correct it to **`font_size`** and save: the font is bigger in every tab right away, and
   the problem is gone.

Every setting is listed with its default in the [settings reference](reference/settings.md);
key bindings are changed the same way (*Preferences: Open User Keymap*, see
[Key bindings](keybindings.md)). Coming from Sublime Text? **Preferences ▸ Import from
Sublime Text…** brings your settings, keys and colour scheme over
([Importing settings](importing-settings.md)).

## Where next

You have seen the highlights. When you are ready for the details:

- [Getting started](getting-started.md) — the window, tabs, projects, sessions and panes
- [Editing](editing.md) — multiple selections, find and replace, line tools, Markdown
- [Code intelligence](language-servers.md) — the language servers and their settings
- [Git](git.md) — hunks and lines, branches, remotes, merge conflicts
- [Debugging](debugging.md) — breakpoints, launch configurations, attaching
- [Terminal and Claude Code](terminal.md), [Claude Code](claude-code.md),
  [Claude actions](claude-actions.md), [Agent changes](agent-changes.md),
  [Review assist](review-assist.md)
- [Docker](docker.md) — the pane, shells, tests, debugging and packages in containers
- [Code review](code-review.md), [MicroPython](micropython.md), [C and C++](cpp.md),
  [Projects inside WSL](wsl.md), [Plugins](plugins.md)
- [Settings](settings.md), [Key bindings](keybindings.md) and the
  [command reference](reference/commands.md)

To start the tour again from scratch, run **Help ▸ Create Tutorial Project…** once more:
you get a fresh copy next to the old one.
