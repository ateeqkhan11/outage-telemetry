# archive/forks

Files from abandoned chain branches (a probe started twice in one minute), moved out of runs/ by scripts/prune_forks.py. The move log is one file per day in log/<YYYY-MM-DD>.md (it was one LOG.md until 29 Nov 2026, split because it neared GitHub's 100 MB file limit).

Correction, 29 Nov 2026: from 12 to 29 Nov the old prune_forks.py also archived normal main-chain files whenever the chain head was newer than the files it could see. Those moves are still listed in the log; the files were moved back into runs/ (or removed here where runs/ already had an identical copy). Only real abandoned-branch files remain in this folder.
