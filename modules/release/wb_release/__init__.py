"""Release module: publishing built mod artifacts to GitHub and Forgejo releases, Modrinth, CurseForge and Maven
repositories.

Every publish is checked against the publication allow-list, quoted as a plan and sent only after an explicit yes;
a project's release (release.ship) goes to all its channels on one yes.
"""
