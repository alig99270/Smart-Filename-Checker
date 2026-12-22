import json
import re
import uuid
import zipfile
import shutil
import hashlib
import difflib
import unicodedata
import os
import queue
import threading
from pathlib import Path, PurePosixPath
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog


# ============================================================
# CONFIGURATION
# ============================================================

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
CATEGORY_DIR = DATA_DIR / "categories"
CATEGORY_INDEX = DATA_DIR / "categories.json"

SEARCH_WARNING_THRESHOLD = 90.0
REFERENCE_DUPLICATE_THRESHOLD = 95.0
MAX_RESULTS = 30  # <--- تغییر به 30 نتیجه
ALL_CATEGORIES_LABEL = "All categories"

TOKEN_PATTERN = re.compile(r"[^\W_]+", flags=re.UNICODE)


# ============================================================
# STORAGE
# ============================================================

def write_json_safely(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )
    temp_path.replace(path)


def category_file(category_id):
    return CATEGORY_DIR / f"{category_id}.json"


def load_categories():
    if not CATEGORY_INDEX.exists():
        return []

    try:
        data = json.loads(CATEGORY_INDEX.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except (OSError, json.JSONDecodeError):
        pass

    return []


def save_categories(categories):
    write_json_safely(CATEGORY_INDEX, categories)


def load_names(category_id):
    """Load a category reference from JSON, supporting older JSON layouts."""
    path = category_file(category_id)

    if not path.exists():
        return []

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        # Do not silently return an empty list: the next Save could overwrite data.
        raise ValueError(f"Could not read reference JSON:\n{path}\n\n{error}") from error

    if isinstance(data, list):
        raw_names = data
    elif isinstance(data, dict):
        raw_names = None
        for key in ("names", "files", "filenames", "references", "items"):
            if isinstance(data.get(key), list):
                raw_names = data[key]
                break
        if raw_names is None:
            raw_names = []
    else:
        raw_names = []

    names = []
    for item in raw_names:
        if isinstance(item, dict):
            value = item.get("name") or item.get("filename") or item.get("file")
        else:
            value = item
        if value is not None and str(value).strip():
            names.append(str(value).strip())
    return names


def save_names(category_id, names):
    write_json_safely(category_file(category_id), {"names": names})


def initialize_storage():
    """Initialize JSON-only storage; no TXT reference file is created or required."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CATEGORY_DIR.mkdir(parents=True, exist_ok=True)

    categories = load_categories()

    if not categories:
        general_id = "general"
        categories = [{"id": general_id, "name": "General"}]
        save_categories(categories)
        if not category_file(general_id).exists():
            save_names(general_id, [])

    for category in categories:
        cid = category.get("id")
        if cid and not category_file(cid).exists():
            save_names(cid, [])

    return categories


# ============================================================
# NORMALIZATION AND SMART SIMILARITY
# ============================================================

def normalize_filename(filename):
    text = str(filename).strip().replace("\\", "/")
    text = PurePosixPath(text).name
    text = PurePosixPath(text).stem
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("ي", "ی").replace("ك", "ک")
    text = text.replace("ۀ", "هٔ")

    text = "".join(
        char for char in text
        if not unicodedata.combining(char)
    )

    return " ".join(text.casefold().split())


def tokenize(filename):
    return TOKEN_PATTERN.findall(normalize_filename(filename))


def token_pair_score(first, second):
    if first == second:
        return 1.0

    if min(len(first), len(second)) < 4:
        return 0.0
    if any(char.isdigit() for char in first + second):
        return 0.0

    return difflib.SequenceMatcher(
        None, first, second, autojunk=False
    ).ratio()


def match_tokens_unordered(tokens_a, tokens_b):
    if not tokens_a or not tokens_b:
        return 0.0

    possible_pairs = []

    for i, word_a in enumerate(tokens_a):
        for j, word_b in enumerate(tokens_b):
            pair_score = token_pair_score(word_a, word_b)
            if pair_score >= 0.78:
                possible_pairs.append((pair_score, i, j))

    possible_pairs.sort(reverse=True)

    used_a = set()
    used_b = set()
    matched_weight = 0.0

    for pair_score, i, j in possible_pairs:
        if i not in used_a and j not in used_b:
            used_a.add(i)
            used_b.add(j)
            matched_weight += pair_score

    return (2.0 * matched_weight / (len(tokens_a) + len(tokens_b))) * 100.0


def lcs_length(tokens_a, tokens_b):
    if not tokens_a or not tokens_b:
        return 0

    if len(tokens_b) > len(tokens_a):
        tokens_a, tokens_b = tokens_b, tokens_a

    previous = [0] * (len(tokens_b) + 1)

    for word_a in tokens_a:
        current = [0] * (len(tokens_b) + 1)

        for j, word_b in enumerate(tokens_b, start=1):
            if token_pair_score(word_a, word_b) >= 0.78:
                current[j] = previous[j - 1] + 1
            else:
                current[j] = max(previous[j], current[j - 1])

        previous = current

    return previous[-1]


def similarity_details(first, second):
    normalized_a = normalize_filename(first)
    normalized_b = normalize_filename(second)

    if not normalized_a or not normalized_b:
        return {
            "overall": 0.0,
            "words": 0.0,
            "order": 0.0,
            "characters": 0.0,
        }

    character_score = difflib.SequenceMatcher(
        None, normalized_a, normalized_b, autojunk=False
    ).ratio() * 100.0

    tokens_a = tokenize(first)
    tokens_b = tokenize(second)

    if not tokens_a or not tokens_b:
        overall = character_score
        word_score = 0.0
        order_score = 0.0
    else:
        word_score = match_tokens_unordered(tokens_a, tokens_b)
        common_ordered = lcs_length(tokens_a, tokens_b)
        order_score = (
            common_ordered / min(len(tokens_a), len(tokens_b))
        ) * 100.0

        overall = (
            0.60 * word_score
            + 0.25 * order_score
            + 0.15 * character_score
        )

    return {
        "overall": round(overall, 2),
        "words": round(word_score, 2),
        "order": round(order_score, 2),
        "characters": round(character_score, 2),
    }


def build_token_index(names):
    index = {}
    for row_index, filename in enumerate(names):
        for token in set(tokenize(filename)):
            index.setdefault(token, set()).add(row_index)
    return index


def find_candidate_indices(query, names, token_index):
    query_tokens = set(tokenize(query))
    if not query_tokens or not token_index:
        return range(len(names))

    candidates = set()
    vocabulary = list(token_index.keys())

    for query_token in query_tokens:
        for indexed_token in vocabulary:
            if token_pair_score(query_token, indexed_token) >= 0.78:
                candidates.update(token_index[indexed_token])

    if not candidates:
        return range(len(names))

    return sorted(candidates)


def find_similar_name(candidate, existing_names, threshold):
    """Return the strongest duplicate candidate, not merely the first one found."""
    normalized_candidate = normalize_filename(candidate)
    if not normalized_candidate:
        return None

    best_match = None

    for old_name in existing_names:
        normalized_old = normalize_filename(old_name)
        if not normalized_old:
            continue

        # Exact normalized match is always a duplicate (extensions are ignored).
        if normalized_candidate == normalized_old:
            details = similarity_details(candidate, old_name)
            return {
                "name": old_name,
                "score": 100.0,
                "details": details,
            }

        details = similarity_details(candidate, old_name)
        score = details["overall"]

        if best_match is None or score > best_match["score"]:
            best_match = {
                "name": old_name,
                "score": score,
                "details": details,
            }

    if best_match and best_match["score"] > threshold:
        return best_match
    return None


# ============================================================
# CATEGORY MANAGEMENT
# ============================================================

categories = initialize_storage()
category_name_to_id = {}


def refresh_categories(select_id=None):
    global categories, category_name_to_id

    categories = load_categories()
    category_name_to_id = {
        item["name"]: item["id"]
        for item in categories
    }

    values = [ALL_CATEGORIES_LABEL] + [item["name"] for item in categories]
    category_combo["values"] = values

    if select_id:
        selected = next(
            (item["name"] for item in categories if item["id"] == select_id),
            None
        )
        category_var.set(selected or (categories[0]["name"] if categories else ""))
    elif category_var.get() not in values:
        category_var.set(categories[0]["name"] if categories else "")

    update_count()


def selected_category_id(show_warning=True):
    selected_name = category_var.get()

    if selected_name == ALL_CATEGORIES_LABEL:
        if show_warning:
            messagebox.showwarning(
                "Select a category",
                "Choose one specific category for adding or importing names."
            )
        return None

    category_id = category_name_to_id.get(selected_name)

    if not category_id and show_warning:
        messagebox.showwarning("Category", "Please select a valid category.")

    return category_id



def choose_write_category():
    """Return the selected category; ask the user when 'All categories' is active."""
    current_id = category_name_to_id.get(category_var.get())
    if current_id:
        return current_id

    available = load_categories()
    if not available:
        messagebox.showwarning("Category", "Create a category before adding reference names.", parent=root)
        return None

    if len(available) == 1:
        category_var.set(available[0]["name"])
        update_count()
        return available[0]["id"]

    dialog = tk.Toplevel(root)
    dialog.title("Choose destination category")
    dialog.geometry("390x170")
    dialog.resizable(False, False)
    dialog.transient(root)
    dialog.grab_set()
    dialog.configure(bg=COLORS["app_bg"])

    selected_var = tk.StringVar(value=available[0]["name"])
    result = {"id": None}

    tk.Label(
        dialog,
        text="Where should this reference be added?",
        bg=COLORS["app_bg"],
        fg=COLORS["navy"],
        font=("Segoe UI", 11, "bold")
    ).pack(anchor="w", padx=18, pady=(18, 8))

    combo = ttk.Combobox(
        dialog,
        textvariable=selected_var,
        values=[item["name"] for item in available],
        state="readonly"
    )
    combo.pack(fill="x", padx=18)

    buttons = ttk.Frame(dialog, style="TFrame")
    buttons.pack(fill="x", padx=18, pady=16)

    def accept():
        name = selected_var.get()
        result["id"] = next((item["id"] for item in available if item["name"] == name), None)
        if result["id"]:
            category_var.set(name)
            update_count()
        dialog.destroy()

    ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
    ttk.Button(buttons, text="Select", style="Primary.TButton", command=accept).pack(side="right", padx=(0, 7))
    combo.focus_set()
    dialog.bind("<Return>", lambda _event: accept())
    root.wait_window(dialog)
    return result["id"]


def add_category():
    name = simpledialog.askstring(
        "New category",
        "Enter a category name:",
        parent=root
    )

    if name is None:
        return

    name = " ".join(name.strip().split())

    if not name:
        messagebox.showwarning("Category", "Category name cannot be empty.")
        return

    if any(item["name"].casefold() == name.casefold() for item in categories):
        messagebox.showwarning("Category", "This category already exists.")
        return

    new_id = uuid.uuid4().hex
    current = load_categories()
    current.append({"id": new_id, "name": name})
    save_categories(current)
    save_names(new_id, [])

    refresh_categories(select_id=new_id)
    status_label.config(text=f"Category created: {name}", foreground="#1976A5")


def delete_category():
    category_id = selected_category_id()
    if not category_id:
        return

    if len(categories) <= 1:
        messagebox.showwarning(
            "Category",
            "At least one category must remain."
        )
        return

    selected_name = category_var.get()

    if not messagebox.askyesno(
        "Delete category",
        f"Delete '{selected_name}' and all its reference names?"
    ):
        return

    current = [item for item in load_categories() if item["id"] != category_id]
    save_categories(current)

    try:
        category_file(category_id).unlink(missing_ok=True)
    except OSError as error:
        messagebox.showerror("Error", f"Could not delete category data:\n{error}")
        return

    refresh_categories()
    status_label.config(text=f"Category deleted: {selected_name}", foreground="#A33A3A")
    clear_results()


# ============================================================
# IMPORT AND ADD OPERATIONS
# ============================================================

def add_names_to_category(names, category_id, progress_callback=None):
    """Append imported names and avoid unnecessary fuzzy comparisons.

    A fuzzy match above the configured threshold must contain at least one
    matching token (unless one filename has no tokens). Therefore, token-index
    candidates can be checked without comparing every imported name to every
    stored reference.
    """
    references = load_names(category_id)
    added = 0
    skipped = 0
    duplicate_examples = []
    normalized_lookup = {}
    token_index = {}
    token_length_buckets = {}
    tokenless_rows = set()

    def add_to_index(filename, row_index):
        normalized = normalize_filename(filename)
        if normalized:
            normalized_lookup.setdefault(normalized, filename)

        tokens = set(tokenize(filename))
        if not tokens:
            tokenless_rows.add(row_index)
            return

        for token in tokens:
            token_index.setdefault(token, set()).add(row_index)
            token_length_buckets.setdefault(len(token), {}).setdefault(token, set()).add(row_index)

    for row_index, old_name in enumerate(references):
        add_to_index(old_name, row_index)

    processed = 0
    for raw_name in names:
        processed += 1
        if progress_callback and processed % 500 == 0:
            progress_callback(f"Checking names: {processed:,} processed…")
        name = str(raw_name).strip()
        if not name:
            continue

        normalized = normalize_filename(name)
        if not normalized:
            continue

        # Exact duplicates are handled in constant time.
        existing_exact = normalized_lookup.get(normalized)
        if existing_exact is not None:
            duplicate = {"name": existing_exact, "score": 100.0}
        else:
            query_tokens = set(tokenize(name))
            candidate_rows = set(tokenless_rows)

            if not query_tokens:
                # With a tokenless query, similarity_details falls back to
                # character similarity for every stored filename.
                candidate_rows.update(range(len(references)))
            else:
                for query_token in query_tokens:
                    candidate_rows.update(token_index.get(query_token, ()))

                    # Tokens shorter than four characters, or containing
                    # digits, are only allowed exact matches by token_pair_score.
                    if len(query_token) < 4 or any(ch.isdigit() for ch in query_token):
                        continue

                    # A SequenceMatcher ratio of 0.78 is impossible when token
                    # lengths fall outside these mathematically safe bounds.
                    token_length = len(query_token)
                    min_length = max(4, (39 * token_length + 60) // 61)
                    max_length = (61 * token_length) // 39

                    for bucket_length in range(min_length, max_length + 1):
                        bucket = token_length_buckets.get(bucket_length, {})
                        for indexed_token, row_ids in bucket.items():
                            if any(ch.isdigit() for ch in indexed_token):
                                continue
                            if token_pair_score(query_token, indexed_token) >= 0.78:
                                candidate_rows.update(row_ids)

            candidate_names = [references[i] for i in sorted(candidate_rows)]
            duplicate = (
                find_similar_name(name, candidate_names, REFERENCE_DUPLICATE_THRESHOLD)
                if candidate_names else None
            )

        if duplicate:
            skipped += 1
            if len(duplicate_examples) < 8:
                duplicate_examples.append(
                    f"{name}  ->  {duplicate['name']} ({duplicate['score']:.1f}%)"
                )
            continue

        row_index = len(references)
        references.append(name)
        add_to_index(name, row_index)
        added += 1

    # A single atomic JSON save happens after the complete batch.
    save_names(category_id, references)
    return added, skipped, duplicate_examples


def add_manual_name():
    name = filename_var.get().strip()
    if not name:
        messagebox.showwarning("Filename", "Enter or paste a filename first.")
        return

    category_id = choose_write_category()
    if not category_id:
        return

    try:
        references = load_names(category_id)
        duplicate = find_similar_name(
            name,
            references,
            REFERENCE_DUPLICATE_THRESHOLD
        )

        if duplicate:
            add_anyway = messagebox.askyesno(
                "Similar reference found",
                f"A similar name already exists in this category.\n\n"
                f"Existing: {duplicate['name']}\n"
                f"Similarity: {duplicate['score']:.2f}%\n\n"
                "Do you still want to add this name?"
            )
            if not add_anyway:
                status_label.config(
                    text="Add cancelled: a similar reference already exists.",
                    foreground=COLORS["warning"]
                )
                return

        references.append(name)
        save_names(category_id, references)
        update_count()
        status_label.config(
            text=f"Added to JSON reference: {name}",
            foreground=COLORS["success"]
        )

    except (OSError, ValueError) as error:
        messagebox.showerror("Add failed", f"Could not update the category JSON file:\n\n{error}")


def browse_folder():
    current_path = folder_path_var.get().strip()
    initial_dir = current_path if Path(current_path).is_dir() else str(Path.home())

    selected_path = filedialog.askdirectory(
        title="Choose a folder to import",
        initialdir=initial_dir,
        mustexist=True
    )

    if selected_path:
        folder_path_var.set(selected_path)
        status_label.config(
            text=f"Selected folder: {selected_path}",
            foreground=COLORS["info"]
        )


# Background import state. Tkinter widgets are only accessed by the main thread.
import_events = queue.Queue()
import_control_widgets = []
import_active = False


def _set_import_controls_enabled(enabled):
    for widget, normal_state in import_control_widgets:
        try:
            widget.configure(state=normal_state if enabled else "disabled")
        except tk.TclError:
            pass


def _iter_folder_names(folder, include_subfolders, progress_callback):
    """Yield file basenames without sorting the entire drive into memory."""
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise NotADirectoryError(f"The selected folder does not exist or is inaccessible:\n{folder}")

    scanned = 0

    def on_walk_error(error):
        raise error

    for current_root, directories, filenames in os.walk(
        str(folder), topdown=True, onerror=on_walk_error, followlinks=False
    ):
        if include_subfolders:
            directories.sort(key=str.casefold)
        else:
            directories[:] = []
        filenames.sort(key=str.casefold)

        for filename in filenames:
            scanned += 1
            if scanned % 2500 == 0:
                progress_callback(f"Reading folder: {scanned:,} files found…")
            yield filename


def _iter_zip_names(zip_path, progress_callback):
    """Read filenames from the ZIP central directory; no extraction is performed."""
    with zipfile.ZipFile(zip_path, "r") as archive:
        entries = archive.infolist()
        total = len(entries)
        for index, item in enumerate(entries, start=1):
            filename = PurePosixPath(item.filename).name
            if index % 5000 == 0:
                progress_callback(f"Reading ZIP index: {index:,} / {total:,} entries…")
            if not item.is_dir() and filename:
                yield filename


def _run_import_worker(kind, selected_path, category_id, include_subfolders):
    """Worker thread: slow disk reads, duplicate checks, and JSON save."""
    def report_progress(message):
        import_events.put(("progress", message))

    try:
        if kind == "folder":
            names_iter = _iter_folder_names(
                selected_path, include_subfolders, report_progress
            )
        else:
            names_iter = _iter_zip_names(selected_path, report_progress)

        processed_count = 0

        def counted_names():
            nonlocal processed_count
            for filename in names_iter:
                processed_count += 1
                yield filename

        added, skipped, examples = add_names_to_category(
            counted_names(), category_id, progress_callback=report_progress
        )

        import_events.put((
            "done", kind, selected_path, processed_count, added, skipped, examples
        ))
    except Exception as error:
        import_events.put(("error", kind, type(error).__name__, str(error)))


def _start_import(kind, selected_path, category_id, include_subfolders=False):
    global import_active

    if import_active:
        return

    import_active = True
    _set_import_controls_enabled(False)
    source_label = "folder" if kind == "folder" else "ZIP archive"
    status_label.config(
        text=f"Importing from {source_label}. The application remains responsive…",
        foreground=COLORS["info"]
    )

    worker = threading.Thread(
        target=_run_import_worker,
        args=(kind, selected_path, category_id, include_subfolders),
        name="ReferenceImportWorker",
        daemon=False
    )
    try:
        worker.start()
    except Exception as error:
        # If the worker cannot be launched, never leave the interface locked.
        import_active = False
        _set_import_controls_enabled(True)
        status_label.config(
            text=f"Could not start import: {error}",
            foreground=COLORS["danger"]
        )
        messagebox.showerror("Import could not start", str(error), parent=root)


def _poll_import_events():
    global import_active

    try:
        while True:
            event = import_events.get_nowait()
            event_type = event[0]

            if event_type == "progress":
                status_label.config(text=event[1], foreground=COLORS["info"])

            elif event_type == "done":
                _, kind, selected_path, processed, added, skipped, examples = event
                import_active = False
                _set_import_controls_enabled(True)
                update_count()

                source_label = "Folder" if kind == "folder" else "ZIP"
                details = (
                    f"Source: {selected_path}\n\n"
                    f"Files found: {processed:,}\n"
                    f"Added: {added:,}\n"
                    f"Skipped as similar (>95%): {skipped:,}"
                )
                if examples:
                    details += "\n\nExamples skipped:\n" + "\n".join(examples)

                status_label.config(
                    text=f"{source_label} import completed: {added:,} added, {skipped:,} skipped.",
                    foreground=COLORS["success"]
                )
                messagebox.showinfo(f"{source_label} imported", details, parent=root)

            elif event_type == "error":
                _, kind, error_type, error_text = event
                import_active = False
                _set_import_controls_enabled(True)

                if kind == "zip" and error_type == "BadZipFile":
                    title = "ZIP error"
                    error_text = "The selected file is not a valid ZIP archive."
                else:
                    title = "Folder import error" if kind == "folder" else "ZIP error"

                status_label.config(text=f"Import failed: {error_text}", foreground=COLORS["danger"])
                messagebox.showerror(title, error_text, parent=root)

    except queue.Empty:
        pass

    try:
        root.after(150, _poll_import_events)
    except tk.TclError:
        pass


def import_folder():
    category_id = choose_write_category()
    if not category_id:
        return

    folder_path = folder_path_var.get().strip()
    if not folder_path:
        browse_folder()
        folder_path = folder_path_var.get().strip()
        if not folder_path:
            return

    _start_import(
        "folder",
        folder_path,
        category_id,
        include_subfolders_var.get()
    )


def import_zip():
    category_id = choose_write_category()
    if not category_id:
        return

    zip_path = filedialog.askopenfilename(
        title="Select ZIP file",
        filetypes=[("ZIP files", "*.zip"), ("All files", "*.*")],
        parent=root
    )

    if not zip_path:
        return

    _start_import("zip", zip_path, category_id)


# ============================================================
# DIRECTORY COMPARISON AND SMART FOLDER SYNC
# ============================================================

def _relative_key(relative_path):
    """Case-insensitive relative path key, suitable for Windows filenames."""
    return str(relative_path).replace("\\", "/").casefold()


def _folder_inventory(folder, include_subfolders):
    folder = Path(folder).expanduser().resolve()
    if not folder.is_dir():
        raise NotADirectoryError(f"Folder does not exist or is inaccessible:\n{folder}")

    candidates = folder.rglob("*") if include_subfolders else folder.iterdir()
    inventory = {}
    for path in candidates:
        if path.is_file():
            relative = path.relative_to(folder)
            inventory[_relative_key(relative)] = (relative, path)
    return folder, inventory


def _directory_inventory(folder, include_subfolders):
    if not include_subfolders:
        return []
    return sorted(
        (path.relative_to(folder) for path in folder.rglob("*") if path.is_dir()),
        key=lambda item: str(item).casefold()
    )


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _paths_overlap(first, second):
    """True when one directory is the same as or nested inside the other."""
    try:
        first.relative_to(second)
        return True
    except ValueError:
        pass
    try:
        second.relative_to(first)
        return True
    except ValueError:
        return False


def _build_folder_sync_plan(source, destination, source_files, destination_files, include_subfolders):
    """Plan moves for unchanged files whose folders changed, and copies for new files."""
    source_keys = set(source_files)
    destination_keys = set(destination_files)

    missing_source = [
        (key, relative, source_path)
        for key, (relative, source_path) in source_files.items()
        if key not in destination_keys
    ]

    # Only destination files whose relative paths disappeared from the source
    # can be candidates for a move. Files at still-valid paths are left alone.
    stale_destination = [
        (key, relative, destination_path)
        for key, (relative, destination_path) in destination_files.items()
        if key not in source_keys
    ]

    # Match by size first, then SHA-256. A match means the file already exists
    # in destination and only needs to be moved to its new relative path.
    stale_by_size = {}
    for record in stale_destination:
        try:
            size = record[2].stat().st_size
        except OSError:
            continue
        stale_by_size.setdefault(size, []).append(record)

    hash_cache = {}

    def cached_hash(path):
        key = str(path)
        if key not in hash_cache:
            hash_cache[key] = _sha256_file(path)
        return hash_cache[key]

    used_destination_paths = set()
    moves = []
    copies = []

    for _key, relative, source_path in missing_source:
        try:
            source_size = source_path.stat().st_size
            source_hash = cached_hash(source_path)
        except OSError as error:
            copies.append({
                "relative": relative,
                "source": source_path,
                "size": None,
                "hash": None,
                "scan_error": str(error),
            })
            continue

        matched_destination = None
        for _dest_key, old_relative, old_path in stale_by_size.get(source_size, []):
            old_identity = str(old_path).casefold()
            if old_identity in used_destination_paths:
                continue
            try:
                if cached_hash(old_path) == source_hash:
                    matched_destination = (old_relative, old_path)
                    used_destination_paths.add(old_identity)
                    break
            except OSError:
                continue

        if matched_destination:
            old_relative, old_path = matched_destination
            moves.append({
                "old_relative": old_relative,
                "old_path": old_path,
                "relative": relative,
                "source": source_path,
                "size": source_size,
                "hash": source_hash,
            })
        else:
            copies.append({
                "relative": relative,
                "source": source_path,
                "size": source_size,
                "hash": source_hash,
                "scan_error": None,
            })

    source_dirs = _directory_inventory(source, include_subfolders)
    destination_dirs = _directory_inventory(destination, include_subfolders)
    source_dir_keys = {_relative_key(path) for path in source_dirs}
    destination_dir_keys = {_relative_key(path) for path in destination_dirs}

    create_dirs = [path for path in source_dirs if _relative_key(path) not in destination_dir_keys]
    stale_dirs = [path for path in destination_dirs if _relative_key(path) not in source_dir_keys]

    return {
        "moves": moves,
        "copies": copies,
        "create_dirs": create_dirs,
        "stale_dirs": stale_dirs,
        "source_count": len(source_files),
        "destination_count": len(destination_files),
    }


def _remove_empty_stale_directories(destination, source_directories, include_subfolders):
    """Remove only empty destination directories absent from source; never delete files."""
    if not include_subfolders:
        return 0

    source_keys = {_relative_key(path) for path in source_directories}
    removed = 0
    directories = [path for path in destination.rglob("*") if path.is_dir()]
    directories.sort(key=lambda path: len(path.parts), reverse=True)

    for directory in directories:
        relative = directory.relative_to(destination)
        if _relative_key(relative) in source_keys:
            continue
        try:
            directory.rmdir()  # succeeds only if empty
            removed += 1
        except OSError:
            pass
    return removed


def open_directory_compare():
    """Compare folders and automatically apply the sync plan after a 2-second quiet period."""
    window = tk.Toplevel(root)
    window.title("Compare Folders & Sync Structure")
    window.geometry("960x700")
    window.minsize(800, 560)
    window.configure(bg=COLORS["app_bg"])
    window.transient(root)

    source_var = tk.StringVar()
    destination_var = tk.StringVar()
    recursive_var = tk.BooleanVar(value=True)
    summary_var = tk.StringVar(value="Enter both folder paths. After 2 seconds without changes, the plan will be applied automatically.")
    sync_plan = None
    last_scan_signature = None
    auto_compare_after_id = None

    body = ttk.Frame(window, padding=16, style="TFrame")
    body.pack(fill="both", expand=True)

    heading = tk.Label(
        body, text="Folder comparison & synchronization",
        bg=COLORS["app_bg"], fg=COLORS["navy"], font=("Segoe UI", 17, "bold")
    )
    heading.pack(anchor="w")
    tk.Label(
        body,
        text="After both paths are entered, synchronization runs automatically 2 seconds after the last change. Existing files are moved when possible; only new files are copied.",
        bg=COLORS["app_bg"], fg=COLORS["muted"], font=("Segoe UI", 9),
        wraplength=900, justify="left"
    ).pack(anchor="w", pady=(2, 12))

    path_card = ttk.LabelFrame(body, text=" FOLDERS ", padding=12, style="Card.TLabelframe")
    path_card.pack(fill="x", pady=(0, 10))
    path_card.columnconfigure(1, weight=1)

    ttk.Label(path_card, text="Source folder:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=5)
    source_entry = ttk.Entry(path_card, textvariable=source_var)
    source_entry.grid(row=0, column=1, sticky="ew", pady=5)

    ttk.Label(path_card, text="Destination folder:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=5)
    destination_entry = ttk.Entry(path_card, textvariable=destination_var)
    destination_entry.grid(row=1, column=1, sticky="ew", pady=5)

    list_card = ttk.LabelFrame(body, text=" SYNC PLAN ", padding=10, style="Card.TLabelframe")
    list_card.pack(fill="both", expand=True)
    list_card.rowconfigure(0, weight=1)
    list_card.columnconfigure(0, weight=1)

    file_table = ttk.Treeview(
        list_card, columns=("action", "relative_path", "details"),
        show="headings", height=16
    )
    file_table.heading("action", text="Action")
    file_table.heading("relative_path", text="File / folder path")
    file_table.heading("details", text="Details")
    file_table.column("action", width=170, minwidth=150, anchor="center")
    file_table.column("relative_path", width=570, minwidth=260, anchor="w")
    file_table.column("details", width=150, minwidth=120, anchor="center")
    file_table.tag_configure("move", background="#EAF3FF", foreground="#174A83")
    file_table.tag_configure("copy", background="#EAF7EF", foreground="#176B3A")
    file_table.tag_configure("folder", background="#F4F0FF", foreground="#5D3C91")
    table_scroll = ttk.Scrollbar(list_card, orient="vertical", command=file_table.yview)
    file_table.configure(yscrollcommand=table_scroll.set)
    file_table.grid(row=0, column=0, sticky="nsew")
    table_scroll.grid(row=0, column=1, sticky="ns")

    summary = tk.Label(
        body, textvariable=summary_var, bg=COLORS["app_bg"], fg=COLORS["muted"],
        font=("Segoe UI", 9, "bold"), anchor="w", justify="left", wraplength=900
    )
    summary.pack(fill="x", pady=(9, 8))

    option_row = ttk.Frame(body, style="TFrame")
    option_row.pack(fill="x", pady=(0, 8))
    recursive_check = ttk.Checkbutton(
        option_row, text="Include subfolders", variable=recursive_var
    )
    recursive_check.pack(side="left")

    action_row = ttk.Frame(body, style="TFrame")
    action_row.pack(fill="x")

    def clear_plan(message=None):
        nonlocal sync_plan, last_scan_signature
        sync_plan = None
        last_scan_signature = None
        for row in file_table.get_children():
            file_table.delete(row)
        if message:
            summary_var.set(message)

    def compare_now(silent=False):
        nonlocal sync_plan, last_scan_signature, auto_compare_after_id
        if auto_compare_after_id is not None:
            try:
                window.after_cancel(auto_compare_after_id)
            except tk.TclError:
                pass
            auto_compare_after_id = None

        clear_plan()
        source_text = source_var.get().strip()
        destination_text = destination_var.get().strip()
        if not source_text or not destination_text:
            message = "Enter both source and destination folder paths."
            summary_var.set(message)
            if not silent:
                messagebox.showwarning("Choose folders", message, parent=window)
            return

        try:
            source, source_files = _folder_inventory(source_text, recursive_var.get())
            destination, destination_files = _folder_inventory(destination_text, recursive_var.get())

            if _paths_overlap(source, destination):
                message = "Source and destination must be separate folders (neither can be inside the other)."
                summary_var.set(message)
                if not silent:
                    messagebox.showwarning("Folders overlap", message, parent=window)
                return

            plan = _build_folder_sync_plan(
                source, destination, source_files, destination_files, recursive_var.get()
            )
            plan["source"] = source
            plan["destination"] = destination
            plan["source_directories"] = _directory_inventory(source, recursive_var.get())
            plan["signature"] = (str(source), str(destination), bool(recursive_var.get()))
            sync_plan = plan
            last_scan_signature = plan["signature"]

            for move in plan["moves"]:
                file_table.insert(
                    "", "end", values=("MOVE EXISTING", str(move["relative"]),
                    f"from: {move['old_relative']}"), tags=("move",)
                )
            for copy in plan["copies"]:
                detail = "new file" if copy.get("scan_error") is None else "hash unavailable"
                file_table.insert(
                    "", "end", values=("COPY NEW", str(copy["relative"]), detail), tags=("copy",)
                )
            for directory in plan["create_dirs"]:
                file_table.insert(
                    "", "end", values=("CREATE FOLDER", str(directory), "directory only"), tags=("folder",)
                )
            for directory in plan["stale_dirs"]:
                file_table.insert(
                    "", "end", values=("CLEAN IF EMPTY", str(directory), "no files deleted"), tags=("folder",)
                )

            moves_count = len(plan["moves"])
            copies_count = len(plan["copies"])
            create_count = len(plan["create_dirs"])
            stale_dir_count = len(plan["stale_dirs"])
            already_at_path = sum(1 for key in source_files if key in destination_files)
            summary_var.set(
                f"Source files: {len(source_files):,}  |  Destination files: {len(destination_files):,}  |  "
                f"Already at matching path: {already_at_path:,}\n"
                f"Move existing files (no copy): {moves_count:,}  |  Copy new files: {copies_count:,}  |  "
                f"Create folders: {create_count:,}  |  Old folders to remove only if empty: {stale_dir_count:,}"
            )

            if moves_count or copies_count or create_count or stale_dir_count:
                summary_var.set(
                    summary_var.get()
                    + "\nThe listed changes will be applied automatically after the 2-second quiet period."
                )
            else:
                summary_var.set(summary_var.get() + "\nDestination structure is already synchronized.")

        except (OSError, ValueError) as error:
            clear_plan(f"Comparison failed: {error}")
            if not silent:
                messagebox.showerror("Comparison failed", str(error), parent=window)

    def auto_compare():
        nonlocal auto_compare_after_id
        auto_compare_after_id = None
        source_text = source_var.get().strip()
        destination_text = destination_var.get().strip()
        if not source_text or not destination_text:
            clear_plan("Enter both folder paths. Automatic comparison will run when both are provided.")
            return
        if not Path(source_text).expanduser().is_dir() or not Path(destination_text).expanduser().is_dir():
            clear_plan("One or both paths are not valid folders yet. Correct the paths; checking will retry 2 seconds after editing.")
            return
        compare_now(silent=True)
        if sync_plan:
            has_actions = bool(
                sync_plan["moves"]
                or sync_plan["copies"]
                or sync_plan["create_dirs"]
                or sync_plan["stale_dirs"]
            )
            if has_actions:
                apply_sync(auto=True)

    def schedule_auto_compare(*_args):
        nonlocal auto_compare_after_id
        if auto_compare_after_id is not None:
            try:
                window.after_cancel(auto_compare_after_id)
            except tk.TclError:
                pass
        clear_plan("Paths/options changed. Checking automatically in 2 seconds…")
        auto_compare_after_id = window.after(2000, auto_compare)

    def choose_directory(target_var, title):
        current = target_var.get().strip()
        initial = current if Path(current).is_dir() else str(Path.home())
        chosen = filedialog.askdirectory(
            parent=window, title=title, initialdir=initial, mustexist=True
        )
        if chosen:
            target_var.set(chosen)  # trace automatically schedules a comparison

    def apply_sync(auto=False):
        if not sync_plan:
            return

        current_signature = (
            str(Path(source_var.get().strip()).expanduser().resolve()),
            str(Path(destination_var.get().strip()).expanduser().resolve()),
            bool(recursive_var.get())
        )
        if current_signature != last_scan_signature:
            messagebox.showwarning(
                "Compare again", "The paths or subfolder option changed. Wait for automatic comparison or compare again.",
                parent=window
            )
            return

        plan = sync_plan
        move_count = len(plan["moves"])
        copy_count = len(plan["copies"])
        create_count = len(plan["create_dirs"])
        stale_dir_count = len(plan["stale_dirs"])

        # User requested automatic synchronization: no extra approval dialog.

        source = plan["source"]
        destination = plan["destination"]
        errors = []
        moved = copied = created_dirs = removed_dirs = skipped = 0

        # First create the directory structure that exists in source.
        for relative_dir in plan["create_dirs"]:
            target_dir = destination / relative_dir
            try:
                if target_dir.exists() and not target_dir.is_dir():
                    errors.append(f"Cannot create folder; a file exists there: {relative_dir}")
                    continue
                target_dir.mkdir(parents=True, exist_ok=True)
                created_dirs += 1
            except OSError as error:
                errors.append(f"Create folder {relative_dir}: {error}")

        # Move unchanged files already present in destination to their new paths.
        # This is a rename within the destination tree, not a second file copy.
        for item in plan["moves"]:
            old_path = item["old_path"]
            target_path = destination / item["relative"]
            source_path = item["source"]
            try:
                if not old_path.is_file() or not source_path.is_file():
                    skipped += 1
                    continue
                if target_path.exists():
                    skipped += 1
                    continue
                if _sha256_file(old_path) != item["hash"] or _sha256_file(source_path) != item["hash"]:
                    skipped += 1
                    errors.append(f"File changed after comparison; not moved: {item['relative']}")
                    continue
                target_path.parent.mkdir(parents=True, exist_ok=True)
                old_path.rename(target_path)
                moved += 1
            except OSError as error:
                errors.append(f"Move {item['old_relative']} -> {item['relative']}: {error}")

        # Copy only source files that did not match any unchanged destination file by content.
        for item in plan["copies"]:
            source_path = item["source"]
            target_path = destination / item["relative"]
            try:
                if not source_path.is_file():
                    skipped += 1
                    continue
                if target_path.exists():
                    skipped += 1
                    continue
                target_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_path, target_path)
                copied += 1
            except OSError as error:
                errors.append(f"Copy {item['relative']}: {error}")

        removed_dirs = _remove_empty_stale_directories(
            destination, plan["source_directories"], recursive_var.get()
        )

        # Re-scan so the table immediately reflects the resulting state.
        compare_now(silent=True)

        report = (
            f"Moved existing files (no copy): {moved}\n"
            f"Copied new files: {copied}\n"
            f"Created folders: {created_dirs}\n"
            f"Removed empty old folders: {removed_dirs}\n"
            f"Skipped: {skipped}\n"
            f"Errors: {len(errors)}"
        )
        if errors:
            report += "\n\nFirst errors:\n" + "\n".join(errors[:8])
        summary_var.set(
            "Synchronization completed. "
            f"Moved: {moved} | Copied: {copied} | Created folders: {created_dirs} | "
            f"Removed empty folders: {removed_dirs} | Skipped: {skipped} | Errors: {len(errors)}"
        )
        if errors:
            summary_var.set(summary_var.get() + "\n" + "\n".join(errors[:5]))
        if not auto:
            messagebox.showinfo("Synchronization completed", report, parent=window)

    def compare_and_sync_now():
        compare_now(silent=False)
        if sync_plan:
            has_actions = bool(
                sync_plan["moves"]
                or sync_plan["copies"]
                or sync_plan["create_dirs"]
                or sync_plan["stale_dirs"]
            )
            if has_actions:
                apply_sync(auto=True)

    compare_button = ttk.Button(
        action_row,
        text="Compare & sync now",
        style="Primary.TButton",
        command=compare_and_sync_now
    )
    compare_button.pack(side="left")
    ttk.Button(action_row, text="Close", command=window.destroy).pack(side="right")

    ttk.Button(
        path_card, text="Browse…",
        command=lambda: choose_directory(source_var, "Select source folder")
    ).grid(row=0, column=2, padx=(8, 0), pady=5)
    ttk.Button(
        path_card, text="Browse…",
        command=lambda: choose_directory(destination_var, "Select destination folder")
    ).grid(row=1, column=2, padx=(8, 0), pady=5)

    recursive_check.configure(command=schedule_auto_compare)

    source_var.trace_add("write", schedule_auto_compare)
    destination_var.trace_add("write", schedule_auto_compare)

    # Conveniently prefill the source from the reference-import path, if available.
    if folder_path_var.get().strip() and Path(folder_path_var.get().strip()).is_dir():
        source_var.set(folder_path_var.get().strip())

    return window


# ============================================================
# SEARCH & AUTO-SEARCH LOGIC
# ============================================================

debounce_timer = None

def on_filename_change(*args):
    """تایمر 1 ثانیه‌ای برای جستجوی خودکار بعد از تایپ یا Paste"""
    global debounce_timer
    if debounce_timer:
        root.after_cancel(debounce_timer)
    
    query = filename_var.get().strip()
    if not query:
        clear_results()
        status_label.config(text="Ready", foreground=COLORS["muted"])
        return
        
    # اجرای تابع جستجو بعد از 1000 میلی‌ثانیه (1 ثانیه)
    debounce_timer = root.after(1000, lambda: check_name(auto=True))

def clear_results():
    for item in results.get_children():
        results.delete(item)


def check_name(event=None, auto=False):
    query = filename_var.get().strip()
    if not query:
        if not auto:
            messagebox.showwarning("Filename", "Enter or paste a filename first.")
        return

    clear_results()
    selected_name = category_var.get()

    if selected_name == ALL_CATEGORIES_LABEL:
        search_categories = categories
    else:
        category_id = selected_category_id()
        if not category_id:
            return
        search_categories = [
            item for item in categories if item["id"] == category_id
        ]

    all_references = []
    try:
        for category in search_categories:
            names = load_names(category["id"])
            token_index = build_token_index(names)
            candidate_rows = find_candidate_indices(query, names, token_index)

            for row_index in candidate_rows:
                all_references.append((category["name"], names[row_index]))
    except (OSError, ValueError) as error:
        messagebox.showerror("Reference read error", str(error))
        return

    if not all_references:
        status_label.config(text="The selected reference category is empty.", foreground="#A36A13")
        return

    matches = []

    for category_name, old_name in all_references:
        details = similarity_details(query, old_name)
        matches.append((details, category_name, old_name))

    matches.sort(key=lambda item: item[0]["overall"], reverse=True)

    for details, category_name, old_name in matches[:MAX_RESULTS]:
        tag = "high" if details["overall"] > SEARCH_WARNING_THRESHOLD else "normal"
        results.insert(
            "",
            "end",
            values=(
                category_name,
                f"{details['overall']:.2f}%",
                f"{details['words']:.2f}%",
                f"{details['order']:.2f}%",
                f"{details['characters']:.2f}%",
                old_name,
            ),
            tags=(tag,)
        )

    best = matches[0][0]
    if best["overall"] > SEARCH_WARNING_THRESHOLD:
        status_label.config(
            text=(
                f"SIMILAR NAME FOUND — best match: {best['overall']:.2f}% "
                f"(warning threshold: >{SEARCH_WARNING_THRESHOLD:.0f}%)"
            ),
            foreground="#B3261E"
        )
    else:
        status_label.config(
            text=f"No match above {SEARCH_WARNING_THRESHOLD:.0f}%. Best match: {best['overall']:.2f}%",
            foreground="#237A45"
        )


# ============================================================
# CLIPBOARD / UI HELPERS
# ============================================================

def auto_paste_on_right_click(event=None):
    if not auto_paste_var.get():
        return "break"

    try:
        clipboard_text = root.clipboard_get().strip()
    except tk.TclError:
        status_label.config(
            text="Clipboard is empty or does not contain text.",
            foreground=COLORS["warning"]
        )
        return "break"

    if not clipboard_text:
        return "break"

    clipboard_text = clipboard_text.splitlines()[0].strip()
    filename_var.set(clipboard_text) # استفاده از StringVar برای تریگر شدن Auto-Search
    filename_entry.icursor(tk.END)
    filename_entry.focus_set()
    return "break"


def update_count(event=None):
    selected_name = category_var.get() if "category_var" in globals() else ""

    try:
        if selected_name == ALL_CATEGORIES_LABEL:
            total = sum(len(load_names(item["id"])) for item in categories)
            count_label.config(text=f"Total reference names: {total} across {len(categories)} categories")
            return

        category_id = category_name_to_id.get(selected_name)
        if category_id:
            count = len(load_names(category_id))
            count_label.config(text=f"Reference names in '{selected_name}': {count}")
        else:
            count_label.config(text="")
    except (OSError, ValueError) as error:
        count_label.config(text="Reference JSON could not be read; data was not overwritten.")
        if "status_label" in globals():
            status_label.config(text=str(error), foreground=COLORS["danger"])


def clear_input():
    filename_var.set("") # خالی کردن فیلد
    clear_results()
    status_label.config(text="Ready", foreground="#666666")
    filename_entry.focus_set()


# ============================================================
# GUI
# ============================================================

COLORS = {
    "app_bg": "#F3F6FB",
    "surface": "#FFFFFF",
    "navy": "#172B4D",
    "navy_light": "#243B60",
    "text": "#243247",
    "muted": "#64748B",
    "border": "#DCE4EF",
    "accent": "#3659D9",
    "accent_hover": "#2948B8",
    "success": "#18794E",
    "warning": "#A15C00",
    "danger": "#B42318",
    "info": "#2163A5",
    "table_alt": "#F7F9FC",
    "table_high": "#FDECEC",
}

root = tk.Tk()
root.title("Smart Filename Similarity Checker")
root.geometry("1180x920") 
root.minsize(980, 800)
root.configure(bg=COLORS["app_bg"])

style = ttk.Style(root)
try:
    style.theme_use("clam")
except tk.TclError:
    pass

style.configure("TFrame", background=COLORS["app_bg"])
style.configure("Card.TFrame", background=COLORS["surface"])
style.configure(
    "TLabel",
    background=COLORS["surface"],
    foreground=COLORS["text"],
    font=("Segoe UI", 10)
)
style.configure(
    "Muted.TLabel",
    background=COLORS["surface"],
    foreground=COLORS["muted"],
    font=("Segoe UI", 9)
)
style.configure(
    "Card.TLabelframe",
    background=COLORS["surface"],
    bordercolor=COLORS["border"],
    relief="solid",
    borderwidth=1
)
style.configure(
    "Card.TLabelframe.Label",
    background=COLORS["surface"],
    foreground=COLORS["navy"],
    font=("Segoe UI", 10, "bold")
)
style.configure(
    "TButton",
    font=("Segoe UI", 9, "bold"),
    padding=(10, 6),
    background="#E9EEF6",
    foreground=COLORS["text"],
    bordercolor=COLORS["border"]
)
style.map(
    "TButton",
    background=[("active", "#DDE6F3"), ("pressed", "#D3DEED")],
    foreground=[("disabled", "#94A3B8")]
)
style.configure(
    "Primary.TButton",
    background=COLORS["accent"],
    foreground="#FFFFFF",
    bordercolor=COLORS["accent"]
)
style.map(
    "Primary.TButton",
    background=[("active", COLORS["accent_hover"]), ("pressed", COLORS["accent_hover"])],
    foreground=[("active", "#FFFFFF")]
)
style.configure(
    "Danger.TButton",
    background="#FCE8E6",
    foreground=COLORS["danger"],
    bordercolor="#F3C7C3"
)
style.map("Danger.TButton", background=[("active", "#F8D7D4")])
style.configure(
    "TEntry",
    padding=(10, 6),
    fieldbackground="#FFFFFF",
    foreground=COLORS["text"],
    bordercolor=COLORS["border"]
)
style.map("TEntry", bordercolor=[("focus", COLORS["accent"])])
style.configure(
    "TCombobox",
    padding=(9, 6),
    fieldbackground="#FFFFFF",
    background="#FFFFFF",
    foreground=COLORS["text"],
    bordercolor=COLORS["border"]
)
style.map(
    "TCombobox",
    fieldbackground=[("readonly", "#FFFFFF")],
    selectbackground=[("readonly", "#E8EEFF")],
    selectforeground=[("readonly", COLORS["text"])]
)
style.configure(
    "Treeview",
    background="#FFFFFF",
    fieldbackground="#FFFFFF",
    foreground=COLORS["text"],
    rowheight=29,
    bordercolor=COLORS["border"],
    font=("Segoe UI", 9)
)
style.configure(
    "Treeview.Heading",
    background="#EDF2F8",
    foreground=COLORS["navy"],
    font=("Segoe UI", 9, "bold"),
    padding=(8, 9),
    relief="flat"
)
style.map(
    "Treeview",
    background=[("selected", "#DCE7FF")],
    foreground=[("selected", COLORS["navy"])]
)
style.configure(
    "TCheckbutton",
    background=COLORS["surface"],
    foreground=COLORS["text"],
    font=("Segoe UI", 9)
)

main = ttk.Frame(root, padding=(18, 16), style="TFrame")
main.pack(fill="both", expand=True)

# Header
header = tk.Frame(main, bg=COLORS["navy"], padx=20, pady=15)
header.pack(fill="x", pady=(0, 10))
header.grid_columnconfigure(0, weight=1)

tk.Label(
    header,
    text="Smart Filename Checker",
    bg=COLORS["navy"],
    fg="#FFFFFF",
    font=("Segoe UI", 19, "bold")
).grid(row=0, column=0, sticky="w")

tk.Label(
    header,
    text="Compare filenames across category-based reference libraries",
    bg=COLORS["navy"],
    fg="#D5DFEF",
    font=("Segoe UI", 9)
).grid(row=1, column=0, sticky="w", pady=(3, 0))

tk.Label(
    header,
    text="LOCAL  •  OFFLINE",
    bg=COLORS["navy_light"],
    fg="#DCE8FF",
    font=("Segoe UI", 8, "bold"),
    padx=11,
    pady=7
).grid(row=0, column=1, rowspan=2, sticky="e", padx=(12, 0))

# ============================================================
# بخش بالایی: قرار دادن 3 کارت به صورت افقی با Grid
# ============================================================
top_frame = ttk.Frame(main, style="TFrame")
top_frame.pack(fill="x", pady=(0, 8))
top_frame.columnconfigure(0, weight=1)
top_frame.columnconfigure(1, weight=1)
top_frame.columnconfigure(2, weight=1)

# --- 1. Category Frame ---
category_frame = ttk.LabelFrame(
    top_frame,
    text="  1. REFERENCE CATEGORY  ",
    padding=(10, 8),
    style="Card.TLabelframe"
)
category_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

category_var = tk.StringVar()
category_combo = ttk.Combobox(
    category_frame,
    textvariable=category_var,
    state="readonly",
    font=("Segoe UI", 10)
)
category_combo.pack(fill="x", pady=(0, 8))
category_combo.bind("<<ComboboxSelected>>", update_count)
import_control_widgets.append((category_combo, "readonly"))

cat_btn_frame = ttk.Frame(category_frame, style="Card.TFrame")
cat_btn_frame.pack(fill="x")
new_category_button = ttk.Button(
    cat_btn_frame,
    text="＋ New",
    command=add_category
)
new_category_button.pack(side="left", padx=(0, 5), expand=True, fill="x")
import_control_widgets.append((new_category_button, "normal"))

delete_category_button = ttk.Button(
    cat_btn_frame,
    text="Delete",
    style="Danger.TButton",
    command=delete_category
)
delete_category_button.pack(side="left", expand=True, fill="x")
import_control_widgets.append((delete_category_button, "normal"))


# --- 2. Filename Frame ---
input_frame = ttk.LabelFrame(
    top_frame,
    text="  2. FILENAME TO CHECK  ",
    padding=(10, 8),
    style="Card.TLabelframe"
)
input_frame.grid(row=0, column=1, sticky="nsew", padx=6)

filename_var = tk.StringVar()
filename_var.trace_add("write", on_filename_change) # <--- اتصال رویداد تغییر متن برای جستجوی خودکار

filename_entry = ttk.Entry(input_frame, textvariable=filename_var, font=("Segoe UI", 11))
filename_entry.pack(fill="x", pady=(0, 8), ipady=2)
filename_entry.bind("<Return>", check_name)
filename_entry.bind("<Button-3>", auto_paste_on_right_click)

auto_paste_var = tk.BooleanVar(value=True)
auto_paste_check = ttk.Checkbutton(
    input_frame,
    text="Paste on right-click",
    variable=auto_paste_var
)
auto_paste_check.pack(anchor="w", pady=(0, 5))

file_btn_frame = ttk.Frame(input_frame, style="Card.TFrame")
file_btn_frame.pack(fill="x")
ttk.Button(
    file_btn_frame,
    text="Check",
    style="Primary.TButton",
    command=check_name
).pack(side="left", padx=(0, 5), expand=True, fill="x")

add_manual_button = ttk.Button(
    file_btn_frame,
    text="＋ Add",
    command=add_manual_name
)
add_manual_button.pack(side="left", padx=(0, 5), expand=True, fill="x")
import_control_widgets.append((add_manual_button, "normal"))

ttk.Button(
    file_btn_frame,
    text="Clear",
    command=clear_input
).pack(side="left", expand=True, fill="x")


# --- 3. Import Frame ---
import_frame = ttk.LabelFrame(
    top_frame,
    text="  3. IMPORT REFERENCE DATA  ",
    padding=(10, 8),
    style="Card.TLabelframe"
)
import_frame.grid(row=0, column=2, sticky="nsew", padx=(6, 0))

folder_path_var = tk.StringVar()
folder_path_entry = ttk.Entry(
    import_frame,
    textvariable=folder_path_var,
    font=("Segoe UI", 9)
)
folder_path_entry.pack(fill="x", pady=(0, 8), ipady=2)

import_btn_frame = ttk.Frame(import_frame, style="Card.TFrame")
import_btn_frame.pack(fill="x", pady=(0, 8))

ttk.Button(
    import_btn_frame,
    text="Browse…",
    command=browse_folder
).pack(side="left", padx=(0, 5), expand=True, fill="x")

folder_import_button = ttk.Button(
    import_btn_frame,
    text="Folder",
    style="Primary.TButton",
    command=import_folder
)
folder_import_button.pack(side="left", padx=(0, 5), expand=True, fill="x")
import_control_widgets.append((folder_import_button, "normal"))

zip_import_button = ttk.Button(
    import_btn_frame,
    text="ZIP",
    command=import_zip
)
zip_import_button.pack(side="left", expand=True, fill="x")
import_control_widgets.append((zip_import_button, "normal"))

include_subfolders_var = tk.BooleanVar(value=True)
ttk.Checkbutton(
    import_frame,
    text="Include subfolders",
    variable=include_subfolders_var
).pack(anchor="w")

# Compare two folders and copy only missing files to the destination.
compare_folders_button = ttk.Button(
    import_frame,
    text="Compare folders & copy missing…",
    command=open_directory_compare
)
compare_folders_button.pack(fill="x", pady=(8, 0))
import_control_widgets.append((compare_folders_button, "normal"))


# Status strip
status_label = tk.Label(
    main,
    text="Ready",
    font=("Segoe UI", 9, "bold"),
    fg=COLORS["muted"],
    bg="#E8EEF7",
    anchor="w",
    padx=12,
    pady=8
)
status_label.pack(fill="x", pady=(0, 8))

# ============================================================
# 4. Results Frame (بزرگترین بخش)
# ============================================================
results_frame = ttk.LabelFrame(
    main,
    text="  4. MOST SIMILAR REFERENCE NAMES  ",
    padding=(9, 9),
    style="Card.TLabelframe"
)
results_frame.pack(fill="both", expand=True)

columns = ("category", "overall", "words", "order", "characters", "filename")
results = ttk.Treeview(
    results_frame,
    columns=columns,
    show="headings",
    height=20 # ارتفاع بیشتر برای جدول
)

results.heading("category", text="Category")
results.heading("overall", text="Overall")
results.heading("words", text="Word overlap")
results.heading("order", text="Word order")
results.heading("characters", text="Characters")
results.heading("filename", text="Reference filename")

results.column("category", width=145, minwidth=110, anchor="center")
results.column("overall", width=88, minwidth=80, anchor="center")
results.column("words", width=105, minwidth=95, anchor="center")
results.column("order", width=100, minwidth=90, anchor="center")
results.column("characters", width=100, minwidth=90, anchor="center")
results.column("filename", width=480, minwidth=260, anchor="w")

vertical_scroll = ttk.Scrollbar(
    results_frame,
    orient="vertical",
    command=results.yview
)
horizontal_scroll = ttk.Scrollbar(
    results_frame,
    orient="horizontal",
    command=results.xview
)
results.configure(
    yscrollcommand=vertical_scroll.set,
    xscrollcommand=horizontal_scroll.set
)
results.grid(row=0, column=0, sticky="nsew")
vertical_scroll.grid(row=0, column=1, sticky="ns")
horizontal_scroll.grid(row=1, column=0, sticky="ew")
results_frame.rowconfigure(0, weight=1)
results_frame.columnconfigure(0, weight=1)
results.tag_configure("high", background=COLORS["table_high"], foreground=COLORS["danger"])
results.tag_configure("normal", background="#FFFFFF", foreground=COLORS["text"])

# Footer / library count
count_label = ttk.Label(main, text="", style="Muted.TLabel")
count_label.pack(anchor="w", pady=(8, 0))

refresh_categories()
category_combo.set(categories[0]["name"] if categories else "")
update_count()
filename_entry.focus_set()

# Start the queue poller once when the GUI launches. Without this first call,
# worker completion events are never handled and import controls stay disabled.
root.after(150, _poll_import_events)

root.mainloop()