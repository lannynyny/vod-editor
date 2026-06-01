-- VOD Editor launcher
-- Double-click to pick video file(s), or drag video file(s) onto the app icon.
-- Runs post.sh in a Terminal window so progress and any errors are visible.

property scriptPath : "/Users/lanny/Claude Code/VOD editor/post.sh"

on run
	set theFiles to choose file with prompt "Select video file(s) to edit:" with multiple selections allowed
	launchEdit(theFiles)
end run

on open theFiles
	launchEdit(theFiles)
end open

on launchEdit(theFiles)
	-- Process each selected file as its own job, one after another (a queue).
	-- Each post.sh run produces its own "<name>_Edit.mp4" beside the input.
	-- Jobs are chained with ";" so one failure doesn't halt the rest of the queue.
	set total to count of theFiles
	set cmd to ""
	set idx to 0
	repeat with f in theFiles
		set idx to idx + 1
		set p to quoted form of (POSIX path of f)
		set cmd to cmd & "echo; echo '==================== Job " & idx & " of " & total & " ===================='; "
		set cmd to cmd & "/bin/bash " & quoted form of scriptPath & " " & p & "; "
	end repeat
	set cmd to cmd & "echo; echo 'All " & total & " job(s) complete. You can close this window.'"
	tell application "Terminal"
		activate
		do script cmd
	end tell
end launchEdit
