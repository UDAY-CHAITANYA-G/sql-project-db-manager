"""App project database tooling.

    config    paths, run-time state and connection parsing (lowest layer)
    console   terminal colour
    diff      the diff engine - what changed in Schema-Model
    generate  migration generation and release assets
    deploy    inspect / baseline / apply / report

Nothing imports upwards: diff and deploy sit on config + console, generate sits on
diff, and the entry scripts beside this package sit on top of all of it.

Entry points (what the GitHub workflows and a developer actually run):

    db_manager.py      interactive menu and the full CLI
    generate_migration.py   generate a migration / rebuild release assets
    sync_project_dbs.py     bring an environment's project databases up to date
"""
