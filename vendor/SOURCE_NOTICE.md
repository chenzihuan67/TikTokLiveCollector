# TikTokLive 6.6.6 editable source

Upstream: https://github.com/isaackogan/TikTokLive

The `tiktoklive-source/` directory contains the actual editable Python modules and package metadata from the Collector's modified wheel, including the original license and additional permissions. The existing modification retains raw websocket messages before typed event parsing. The source is from the supplied wheel, not a verified upstream source checkout; original upstream development tests and exact patch history were not supplied. The original wheel included a cached Python 3.13 bytecode file, which has been removed. No Python module content was changed in this packaging step.

Run `python vendor/rebuild_tiktoklive_wheel.py` to reconstruct the included wheel, including its RECORD hashes. The Windows installer pins the rebuilt wheel SHA-256. If modifying the dependency, update the pinned hash and regenerate the release manifest. Preserve the upstream license and notices. Sections 18–19 describe downstream integration and network-service conditions; they do not waive obligations for the modified library itself.
