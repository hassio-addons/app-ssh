if [[ -z "$TMUX" ]] && [[ $- == *i* ]]; then
  exec tmux -u new -A -s homeassistant bash -l
fi
