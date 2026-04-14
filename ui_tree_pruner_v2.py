#!/usr/bin/env python3
"""
UI Accessibility Tree Pruner for ClawMobile (v2 — Corrected)
=============================================================
Filters irrelevant nodes from the Android UI accessibility tree
to reduce token consumption and improve LLM response latency.

Corrections from v1:
  - Handles Android 15 dump path fallback (/data/local/tmp/)
  - Adds DroidRun Portal tree query support
  - Runs in Termux directly (not proot Ubuntu)
  - Added more pruning targets for better reduction

Usage (run in Termux, NOT inside proot):
    pkg install python -y   # if python3 not installed
    python3 ui_tree_pruner.py

    # To also show DroidRun Portal comparison:
    python3 ui_tree_pruner.py --portal

Requirements:
    - ADB connected: `adb devices` should show your device
    - Python 3.x (Termux)
    - For --portal: DroidRun Portal app installed and accessibility enabled
"""

import xml.etree.ElementTree as ET
import sys
import time
import subprocess
import os
import json
import argparse

# ──────────────────────────────────────────────────────────────
# Configuration: which nodes to prune
# ──────────────────────────────────────────────────────────────

# Generic container classes — layout wrappers with no direct user value
PRUNE_CLASSES = {
    "android.view.View",
    "android.widget.Space",
    "android.widget.FrameLayout",
    "android.widget.LinearLayout",
    "android.widget.RelativeLayout",
    "android.widget.GridLayout",
    "android.widget.TableLayout",
    "android.widget.TableRow",
    "androidx.constraintlayout.widget.ConstraintLayout",
    "androidx.coordinatorlayout.widget.CoordinatorLayout",
    "androidx.core.widget.NestedScrollView",
    "androidx.appcompat.widget.LinearLayoutCompat",
    "androidx.cardview.widget.CardView",
    "android.view.ViewGroup",
    "android.widget.AbsoluteLayout",
}

# Resource ID prefixes for system UI chrome (not app content)
SYSTEM_RESOURCE_PREFIXES = [
    "com.android.systemui",
    "android:id/statusBarBackground",
    "android:id/navigationBarBackground",
    "android:id/statusbar",
    "android:id/navigation_bar",
    "android:id/content",  # root content frame (redundant wrapper)
]

# Attributes indicating a node is interactive (keep even if class is generic)
INTERACTIVE_ATTRS = [
    "clickable", "focusable", "checkable",
    "scrollable", "long-clickable", "editable"
]


def parse_bounds(bounds_str):
    """Parse '[left,top][right,bottom]' → (l, t, r, b) or None."""
    try:
        parts = bounds_str.replace("][", ",").strip("[]").split(",")
        return tuple(map(int, parts))
    except (ValueError, IndexError):
        return None


def should_prune(node):
    """Decide if a UI node should be pruned."""
    attrib = node.attrib

    # 1. Not visible to user
    if attrib.get("visible-to-user") == "false":
        return True

    # 2. Zero-area or tiny bounds
    bounds = attrib.get("bounds", "")
    if bounds:
        parsed = parse_bounds(bounds)
        if parsed:
            left, top, right, bottom = parsed
            width = right - left
            height = bottom - top
            if width <= 0 or height <= 0:
                return True
            # Tiny decorative elements (< 3px in either dimension)
            if width <= 3 and height <= 3:
                return True

    # 3. System UI chrome
    resource_id = attrib.get("resource-id", "")
    for prefix in SYSTEM_RESOURCE_PREFIXES:
        if resource_id.startswith(prefix):
            return True

    # 4. Package is systemui (entire node belongs to system overlay)
    package = attrib.get("package", "")
    if package == "com.android.systemui":
        return True

    # 5. Generic containers with no content and no interactivity
    class_name = attrib.get("class", "")
    text = attrib.get("text", "").strip()
    content_desc = attrib.get("content-desc", "").strip()
    is_interactive = any(attrib.get(a) == "true" for a in INTERACTIVE_ATTRS)

    if class_name in PRUNE_CLASSES:
        if not text and not content_desc and not is_interactive:
            return True

    # 6. NAF (Not Accessibility Friendly) nodes with no content
    if attrib.get("NAF") == "true" and not text and not content_desc:
        return True

    # 7. Enabled=false and no text (disabled invisible elements)
    if attrib.get("enabled") == "false" and not text and not content_desc:
        return True

    return False


def prune_tree(node):
    """Recursively prune. Children of pruned nodes are promoted upward."""
    kept_children = []
    for child in list(node):
        if should_prune(child):
            kept_children.extend(collect_survivors(child))
        else:
            prune_tree(child)
            kept_children.append(child)

    # Replace children with kept list
    for child in list(node):
        node.remove(child)
    for child in kept_children:
        node.append(child)

    return node


def collect_survivors(node):
    """From a pruned parent, collect descendants that should survive."""
    result = []
    for child in node:
        if should_prune(child):
            result.extend(collect_survivors(child))
        else:
            prune_tree(child)
            result.append(child)
    return result


def count_nodes(node):
    """Count total nodes in the XML tree."""
    return 1 + sum(count_nodes(c) for c in node)


def estimate_tokens(text):
    """Rough token estimate: ~4 characters per token for structured text."""
    return len(text) // 4


def bar(pct, width=25):
    """ASCII progress bar."""
    filled = int(width * pct / 100)
    return f"[{'█' * filled}{'░' * (width - filled)}] {pct:.1f}%"


# ──────────────────────────────────────────────────────────────
# UI tree acquisition methods
# ──────────────────────────────────────────────────────────────

def dump_via_uiautomator():
    """Method 1: Standard uiautomator dump (XML format)."""
    # Try default path first
    subprocess.run(
        ["adb", "shell", "uiautomator", "dump"],
        capture_output=True, text=True, timeout=10
    )
    result = subprocess.run(
        ["adb", "shell", "cat", "/sdcard/window_dump.xml"],
        capture_output=True, text=True, timeout=10
    )

    if result.stdout.strip() and "<hierarchy" in result.stdout:
        return result.stdout

    # Fallback: explicit path (some Android 15 devices restrict /sdcard)
    subprocess.run(
        ["adb", "shell", "uiautomator", "dump", "/data/local/tmp/ui_dump.xml"],
        capture_output=True, text=True, timeout=10
    )
    result = subprocess.run(
        ["adb", "shell", "cat", "/data/local/tmp/ui_dump.xml"],
        capture_output=True, text=True, timeout=10
    )

    if result.stdout.strip() and "<hierarchy" in result.stdout:
        return result.stdout

    return ""


def dump_via_portal():
    """Method 2: DroidRun Portal content provider (JSON format).
    This is what ClawMobile actually uses at runtime."""
    try:
        result = subprocess.run(
            ["adb", "shell", "content", "query", "--uri",
             "content://com.droidrun.portal/a11y_tree"],
            capture_output=True, text=True, timeout=10
        )
        return result.stdout
    except subprocess.TimeoutExpired:
        return ""


def check_adb():
    """Verify ADB connection."""
    result = subprocess.run(
        ["adb", "devices"], capture_output=True, text=True, timeout=5
    )
    lines = result.stdout.strip().split("\n")[1:]
    devices = [l for l in lines if l.strip() and "device" in l and "unauthorized" not in l]
    return devices


# ──────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="ClawMobile UI Tree Pruner — system optimization demo"
    )
    parser.add_argument(
        "--portal", action="store_true",
        help="Also query DroidRun Portal for comparison"
    )
    args = parser.parse_args()

    print()
    print("╔" + "═" * 58 + "╗")
    print("║  ClawMobile UI Tree Pruner — System Optimization Demo   ║")
    print("║  OS Assignment 2: Before vs After Comparison            ║")
    print("╚" + "═" * 58 + "╝")

    # ── Step 1: Check ADB ──
    print("\n[Step 1] Checking ADB connection...")
    devices = check_adb()
    if not devices:
        print("  ✗ No ADB device found.")
        print("  Try: adb connect 127.0.0.1:5555")
        print("  Or re-pair via Developer Options → Wireless Debugging")
        sys.exit(1)
    print(f"  ✓ Device: {devices[0].split()[0]}")

    # ── Step 2: Dump UI tree ──
    print("\n[Step 2] Dumping UI accessibility tree via uiautomator...")
    try:
        raw_xml = dump_via_uiautomator()
    except subprocess.TimeoutExpired:
        print("  ✗ ADB command timed out.")
        sys.exit(1)

    if not raw_xml or "<hierarchy" not in raw_xml:
        print("  ✗ Could not dump UI tree.")
        print("  Make sure the screen is unlocked and an app is open.")
        sys.exit(1)

    # ── Step 3: Analyze original ──
    try:
        original_tree = ET.fromstring(raw_xml)
    except ET.ParseError as e:
        print(f"  ✗ XML parse error: {e}")
        sys.exit(1)

    original_count = count_nodes(original_tree)
    original_size = len(raw_xml)
    original_tokens = estimate_tokens(raw_xml)

    print(f"  ✓ Tree captured ({original_count} nodes)")

    print(f"\n{'─' * 60}")
    print(f"  BEFORE PRUNING (Raw accessibility tree)")
    print(f"{'─' * 60}")
    print(f"  Total UI nodes:        {original_count}")
    print(f"  XML size:              {original_size:,} bytes")
    print(f"  Estimated LLM tokens:  ~{original_tokens:,}")
    print(f"  Fullness:              {bar(100)}")

    # ── Step 4: Prune ──
    print(f"\n[Step 3] Applying semantic pruning optimization...")
    start = time.time()
    pruned_tree = ET.fromstring(raw_xml)
    prune_tree(pruned_tree)
    elapsed_ms = (time.time() - start) * 1000

    pruned_xml = ET.tostring(pruned_tree, encoding="unicode")
    pruned_count = count_nodes(pruned_tree)
    pruned_size = len(pruned_xml)
    pruned_tokens = estimate_tokens(pruned_xml)

    print(f"  ✓ Pruning completed in {elapsed_ms:.1f} ms")

    remaining_pct = (pruned_count / original_count * 100) if original_count else 0

    print(f"\n{'─' * 60}")
    print(f"  AFTER PRUNING (Optimized tree)")
    print(f"{'─' * 60}")
    print(f"  Total UI nodes:        {pruned_count}")
    print(f"  XML size:              {pruned_size:,} bytes")
    print(f"  Estimated LLM tokens:  ~{pruned_tokens:,}")
    print(f"  Remaining:             {bar(remaining_pct)}")

    # ── Step 5: Results ──
    node_red = ((original_count - pruned_count) / original_count * 100) if original_count else 0
    token_red = ((original_tokens - pruned_tokens) / original_tokens * 100) if original_tokens else 0
    size_red = ((original_size - pruned_size) / original_size * 100) if original_size else 0

    print(f"\n{'═' * 60}")
    print(f"  OPTIMIZATION RESULTS")
    print(f"{'═' * 60}")
    print(f"  Nodes removed:         {original_count - pruned_count} / {original_count}  ({node_red:.1f}% reduction)")
    print(f"  Token savings:         ~{original_tokens - pruned_tokens:,} tokens  ({token_red:.1f}% reduction)")
    print(f"  Size savings:          {original_size - pruned_size:,} bytes  ({size_red:.1f}% reduction)")
    print(f"  Pruning overhead:      {elapsed_ms:.1f} ms  (negligible vs ~1-3s API call)")
    print(f"{'═' * 60}")

    print(f"\n  SYSTEM IMPACT:")
    print(f"  • LLM latency:  ~{token_red:.0f}% fewer input tokens → faster inference")
    print(f"  • API cost:     ~{token_red:.0f}% fewer tokens per UI action step")
    print(f"  • Accuracy:     Cleaner tree → less noise → better element selection")
    print(f"  • Memory:       {size_red:.0f}% less data buffered in mobile RAM")

    # ── Save files ──
    with open("ui_tree_original.xml", "w") as f:
        f.write(raw_xml)
    with open("ui_tree_pruned.xml", "w") as f:
        f.write(pruned_xml)

    print(f"\n  Saved for comparison:")
    print(f"  • ui_tree_original.xml ({original_count} nodes)")
    print(f"  • ui_tree_pruned.xml   ({pruned_count} nodes)")

    # ── Optional: DroidRun Portal comparison ──
    if args.portal:
        print(f"\n{'─' * 60}")
        print(f"  DROIDRUN PORTAL COMPARISON")
        print(f"{'─' * 60}")
        portal_data = dump_via_portal()
        if portal_data and len(portal_data) > 10:
            portal_size = len(portal_data)
            portal_tokens = estimate_tokens(portal_data)
            print(f"  Portal tree size:      {portal_size:,} bytes")
            print(f"  Portal est. tokens:    ~{portal_tokens:,}")
            print(f"  (Portal does basic size filtering but not semantic pruning)")
            print(f"  Our pruned tree:       {pruned_size:,} bytes")
            if portal_tokens > pruned_tokens:
                extra_savings = ((portal_tokens - pruned_tokens) / portal_tokens * 100)
                print(f"  Additional savings:    ~{extra_savings:.0f}% beyond Portal's filtering")
        else:
            print(f"  ✗ DroidRun Portal not available or not responding.")
            print(f"    Make sure the Portal app is installed and accessibility is enabled.")

    print()


if __name__ == "__main__":
    main()
