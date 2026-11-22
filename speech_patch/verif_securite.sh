#!/bin/bash
# verif_securite.sh — Vérifie le lidar et le gardien de sécurité ; relance si besoin.
# Usage (cmd ou PowerShell) : ssh robot "curl -fsSL '<URL>/verif_securite.sh' | bash"
# Relance = redémarrage du watchdog (remet à zéro ses compteurs : au bout de 5
# relances d'un même programme il abandonne) ; c'est lui qui relance ce qui manque.
source /opt/ros/humble/setup.bash
source /home/ubuntu/ros2_ws/install/setup.bash 2>/dev/null
D=/home/ubuntu/speech_patch

hz() { timeout 6 ros2 topic hz "$1" 2>/dev/null | grep -m1 'average rate' | awk '{printf "%.1f", $3}'; }

bilan() {
  G=$(pgrep -fc '[g]ardien_securite.py' || true)
  W=$(pgrep -fc '[r]obot_watchdog.py' || true)
  R=$(hz /scan_raw); S=$(hz /scan)
  echo "  port lidar       : $(readlink /dev/lidar 2>/dev/null || echo ABSENT)"
  echo "  lidar brut       : ${R:-MUET} Hz   (/scan_raw, attendu ~10)"
  echo "  lidar filtré     : ${S:-MUET} Hz   (/scan, attendu ~10)"
  echo "  gardien sécurité : $G processus (attendu 1)"
  echo "  surveillance     : $W processus (attendu 1)"
  echo "  état du gardien  : $(timeout 5 ros2 topic echo --once /robot/securite/etat 2>/dev/null | head -1 | cut -c1-150)"
  [ -n "$R" ] && [ -n "$S" ] && [ "$G" = 1 ] && [ "$W" = 1 ]
}

echo "== Vérification =="
if bilan; then echo "TOUT VA BIEN : rien à relancer."; exit 0; fi

echo
echo "== Problème détecté : relance de la surveillance (elle relance ce qui manque) =="
[ "$(pgrep -fc '[g]ardien_securite.py' || true)" -gt 1 ] && pkill -f '[g]ardien_securite.py'
bash "$D/start_watchdogs.sh"
echo "Attente 75 s (la surveillance vérifie toutes les 10 s, 2 échecs avant relance)..."
sleep 75
echo
echo "== Nouvelle vérification =="
if bilan; then echo "RÉPARÉ."; else
  echo "TOUJOURS EN PANNE. Dernières actions de la surveillance :"
  grep -a -i -e lidar -e scan -e gardien /tmp/watchdog.log | tail -8
fi
