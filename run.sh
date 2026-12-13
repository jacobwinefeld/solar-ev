#!/data/data/com.termux/files/usr/bin/sh
# Keeps the dashboard running: if app.py ever crashes, start it again after 10 s.
cd ~/solar-ev
while true; do
  python app.py
  echo "app.py exited, restarting in 10 s"
  sleep 10
done
