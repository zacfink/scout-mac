#!/bin/zsh
# Makes the token (once), installs and (re)starts the listener, then checks it answers over Tailscale.
set -e
here=${0:A:h}; label=ca.zacfinkelstein.scout-listener; tok=~/.config/scout/claude-token
[[ -s $tok ]] || { mkdir -p ~/.config/scout; (umask 077; python3 -c 'import secrets;print(secrets.token_urlsafe(32))' > $tok) }
plist=~/Library/LaunchAgents/$label.plist
sed "s#@HOME@#$HOME#g; s#@HERE@#$here#g; s#@PYTHON@#$(command -v python3)#g" $here/scout-listener.plist > $plist
launchctl bootout gui/$UID/$label 2>/dev/null || true
for i in 1 2 3 4 5; do launchctl bootstrap gui/$UID $plist && break; sleep 1; done  # bootout is async: error 5 until it finishes
sleep 2
ip=$(python3 $here/listener.py --ip)
curl -sf -H "Authorization: Bearer $(cat $tok)" http://$ip:8090/health && echo " listener up at http://$ip:8090"
