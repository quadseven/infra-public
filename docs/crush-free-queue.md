# Filing a ticket for the free-lane queue

The free-lane queue processes tickets labelled `crush:free` in four public repositories:

- wow-overseer
- loom
- grug
- infra-public

## Required sections

A ticket body must have these four level-2 headings in order:

## Task
What the work is, in one or two sentences.

## Context
Background the worker needs: links, constraints, and any files to read.

## Acceptance
Checkbox items written as read-backs. Each box names the observation that proves the work is done. The worker ticks them; the closer verifies them.

## Source
Who filed the ticket and why (for example: "Rex PM session, end-to-end proof of free-lane intake").

## What gets rejected

Tickets missing any section, carrying the label in another repository, or repeating the title of an open queued ticket are returned with one comment and the label removed.

These repositories are public, so leave internal hostnames, secrets and private repository references out of a ticket.
