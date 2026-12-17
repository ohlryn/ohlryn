#!/bin/sh
# Accept Git diff revisions or --cached. Never infer scope from a truncated file list.
set -eu

# Include deletions and both sides of a rename. Empty and unreadable ranges use full CI.
# Use a glob so a directory named README.md does not exclude its contents.
git diff --quiet --no-renames "$@" -- . ':(exclude,glob)docs/**/*.md' ':(exclude,glob)README.m[d]' || exit 1
if git diff --quiet --no-renames "$@" -- .; then
    exit 1
else
    test "$?" = 1
fi
