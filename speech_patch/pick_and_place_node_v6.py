#!/usr/bin/env python3
# encoding: utf-8
"""pick_and_place_node_v6 - pick-and-place piloté par la calibration (teach_pick_v6).

Différence avec v5: plus aucun paramètre à deviner. La position du bras,
la position cible du cube dans l'image (x, y, taille) et la fermeture de la
pince viennent de pick_calib.json produit par teach_pick_v6.py.

Séquence:
  1. Cherche le cube rouge (/color_detect_node/color_info)
  2. Positionnement: centre le cube sur target_x (rotation) et avance
     jusqu'à ce que sa taille atteigne target_size. Les logs err=(x, taille)
     doivent baisser jusqu'à « En position ».
  3. Préhension: descend le bras aux positions servos apprises, ferme la
     pince à gripper_close, remonte le bras.

Déclencheur (étape 2) : /robot/ordre {"action": "attrape"} envoyé par routeur_ordres.py
(voix, micro du PC, zone de texte ou touche P de la page). Fin : /robot/ordre/fin.
Calibration: /home/ubuntu/speech_patch/pick_calib.json (rechargé à chaque run).
"""

import json
import math
import os
import sys
import threading
import time

import rclpy
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from rclpy.qos import QoSProfile, DurabilityPolicy, ReliabilityPolicy
from std_msgs.msg import String, Bool
from geometry_msgs.msg import Twist
from nav_msgs.msg import Odometry
from interfaces.msg import ColorsInfo
from servo_controller_msgs.msg import ServosPosition
from servo_controller.bus_servo_control import set_servo_position

sys.path.insert(0, '/home/ubuntu/speech_patch')
import pick_calib

# Optique du repère depth (640x400) - mêmes valeurs que pick_and_place_servo.py
DEFAULT_FX = 423.376

TARGET_COLOR = 'red'
CMD_VEL_RATE = 0.05
DETECT_TIMEOUT = 5.0
TOL_X_PX = 8           # tolérance centrage (pixels) — 15 avant le 15/11
TOL_SIZE_PX = 4        # tolérance taille (pixels) — repli si le réglage n'a pas de y
TOL_Y_PX = 12          # tolérance hauteur du cube dans l'image (pixels) ≈ 5 mm
PX_Y_PAR_M = 2600.0    # mesuré le 15/11 : ~26 px de y par cm d'avance
VITESSE_FINE = 0.03    # m/s pour les pas < 2 cm : à 0,08 m/s le robot dépassait de ~1 cm
TOL_OSCILLATION_PX = 26  # après 3 changements de sens, on accepte à ±1 cm
STEP_FORWARD_M = 0.04  # pas d'avance par itération
MAX_ITER = 90          # 60 avant le suivi du poignet (déplacements de poignet en plus)
# Suivi du cube par le poignet (moteur 4) pendant l'approche — 16/11.
# Avec la position de regard choisie le 16/11, le cube doit finir en bas de l'image
# (y=356 sur ~400) : de loin il est hors champ en haut, ou sort en bas au moindre écart.
# Le poignet relève la caméra pour garder le cube dans l'image ; la distance est alors
# estimée en « y équivalent position de regard » : y - K x (poignet - regard),
# K (px par unité de poignet, signé) étant mesuré en début d'approche.
# Le réglage final et la décision « en position » se font TOUJOURS poignet revenu
# à la position de regard : le réglage (teach) reste valable.
SERVO_POIGNET = 4
POIGNET_ECART_MAX = 200   # écart max au poignet de regard (unités moteur)
POIGNET_PAS_MAX = 100     # déplacement max par correction
POIGNET_SONDE = 25        # petit déplacement pour mesurer K
Y_HAUT = 80               # cube trop haut dans l'image -> on relève la caméra
Y_BAS = 330               # cube trop bas (poignet relevé) -> on la rabaisse
Y_SUIVI = 220             # hauteur visée dans l'image pendant le suivi
# Survol (16/11) : après l'approche en regard, bras en pose de survol (caméra
# au-dessus du point de prise) ; on amène le cube à sa place apprise dans l'image
# par petits pas (avant/arrière + crabe), gains appris en roulant. Plus d'avance à
# l'aveugle : c'était la cause des écarts aléatoires (±1 à 3 cm).
SURVOL_TOL_PX = 10
SURVOL_PAS_MAX = 0.02      # m par correction (avant/arrière)
SURVOL_PAS_MAX_CRABE = 0.008  # crabe : 16/11, pas de 1,3-1,9 cm -> allers-retours
SURVOL_VITESSE = 0.03      # m/s
SURVOL_GAIN_INIT = 3000.0  # px/m, corrigé après chaque pas
SURVOL_ITER = 50
SURVOL_RECHERCHE_PAS = 0.02
# Alignement de la pince sur les faces du cube (22/11) : rotation du poignet (moteur 5)
# mesurée en boucle — la caméra tourne avec la pince, on vérifie l'effet d'un petit
# essai de rotation avant de tourner pour de bon.
SERVO_ROT = 5
ROT_SONDE = 40            # unités (~10°)
ROT_MAX = 200             # ±200 unités (~±48°) autour de la position apprise
ANGLE_MIN_DEG = 6         # en dessous : pas de rotation
RETOUR_PX = 50            # y équivalent à moins de 50 px (~2 cm) du but -> poignet en regard
MAX_LOST = 3           # itérations consécutives sans cube avant abandon
TURN_DEADZONE = 0.02   # rad

ODOM_STALE_S = 0.5     # odom considérée perdue si aucun message depuis ce délai
COLOR_SETTLE_S = 0.15  # ignore les détections reçues moins de 0.15 s après l'appel
                       # (images prises pendant le mouvement précédent)

# Déclenchement: un verbe d'action ET le mot « cube »/« bloc » (le seul objet que
# ce nœud sait attraper). Les mots trop vagues (objet, balle, rouge, cherche,
# trouve...) déclenchaient le bras en pleine conversation.
TRIGGER_VERBS = ['attrape', 'attraper', 'ramasse', 'ramasser', 'prends', 'prendre',
                 'saisis', 'saisir', 'va chercher', 'pick', 'grab']
TRIGGER_OBJECTS = ['cube', 'bloc', 'block']
# Ces phrases appartiennent à autonomous_mission_node (« attrape tous les cubes »):
# sans cette exclusion, les deux nœuds démarraient en même temps (conflit roues + bras).
MISSION_WORDS = ['tous', 'tout', 'mission', 'collecte', 'pick all']

# Arrêt d'urgence: un de ces mots sur /vocal_detect/asr_result interrompt
# immédiatement la séquence en cours (voix, ou touche 0/ESPACE du keypad web).
STOP_WORDS = ['stop', 'arrête', 'arrete', 'arrêtes', 'arretes', 'halte',
              'urgence', 'pas bouger', 'stoppe']


class PickAndPlaceV6(Node):
    def __init__(self):
        super().__init__('pick_and_place_node_v6')
        self._lock = threading.Lock()
        self._busy = False
        self._abort = False
        self._latest_color = None
        self._verrou = False      # arrêt général du gardien
        self._odom_x = 0.0
        self._odom_y = 0.0
        self._odom_yaw = 0.0
        self._odom_stamp = 0.0    # time.monotonic() du dernier message /odom
        self._color_stamp = 0.0   # time.monotonic() du dernier message couleur

        # Étape 1 : les roues passent par gardien_securite.py (obstacles, arrêt général)
        self.cmd_vel_pub = self.create_publisher(Twist, '/robot/cmd_vel/auto', 1)
        self.tts_pub = self.create_publisher(String, '/tts_node/tts_text', 1)
        self.servo_pub = self.create_publisher(ServosPosition, 'servo_controller', 1)

        # Étape 2 : le déclenchement vient du routeur (/robot/ordre) ; les phrases
        # restent écoutées uniquement pour l'arrêt (« stop »), en secours du gardien.
        self.create_subscription(
            String, '/vocal_detect/asr_result', self._asr_cb, 1)
        self.create_subscription(String, '/robot/ordre', self._ordre_cb, 10)
        self.pub_fin = self.create_publisher(String, '/robot/ordre/fin', 10)
        self._ordre_id = None
        self._resultat = ('echec', '')
        self.create_subscription(
            ColorsInfo, '/color_detect_node/color_info', self._color_cb, 1)
        self.create_subscription(
            Odometry, '/odom', self._odom_cb, 1)
        self.create_subscription(
            Bool, '/robot/estop_etat', self._estop_cb,
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                            reliability=ReliabilityPolicy.RELIABLE))

        # Réglage de la prise depuis l'interface (boutons ±0,5 cm) — 16/11
        latch = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                           reliability=ReliabilityPolicy.RELIABLE)
        self.pub_corr = self.create_publisher(String, '/robot/pick/correction_etat', latch)
        self.create_subscription(String, '/robot/pick/correction', self._corr_cb, 10)

        calib = pick_calib.load_calib()
        self._publier_corr(calib)
        if calib:
            self.get_logger().info(
                f'✅ Calibration chargee: target=({calib[pick_calib.KEY_TARGET_X]:.0f},'
                f'{calib[pick_calib.KEY_TARGET_Y]:.0f}) '
                f'taille={calib[pick_calib.KEY_TARGET_SIZE]:.0f}px '
                f'bruit=+-{calib[pick_calib.KEY_NOISE]:.1f}px')
        else:
            self.get_logger().warn(
                f'⚠️ PAS de calibration ({pick_calib.calib_path()}). '
                'Lancez teach_pick_v6.py d\'abord — valeurs de secours utilisees.')
        self.get_logger().info('pick_and_place_node_v6 pret (touche P ou voix pour lancer)')

    # ─── callbacks ───

    def _asr_cb(self, msg):
        text = msg.data.strip().lower()
        if not text:
            return
        self.get_logger().info(f'ASR: "{text}"')
        if self._is_stop(text):
            with self._lock:
                running = self._busy
                if running:
                    self._abort = True
            self._stop()
            if running:
                self.get_logger().warn('🛑 ARRET D\'URGENCE demandé - séquence interrompue')
            return
        # (plus de déclenchement direct ici : voir _ordre_cb)

    def _ordre_cb(self, msg):
        """Ordre du routeur : {"id": "r3", "action": "attrape", "couleur": "rouge"}."""
        try:
            o = json.loads(msg.data)
        except ValueError:
            return
        # Ordre renvoyé par le routeur (accusé de réception perdu) : déjà pris
        if o.get('id') and o.get('id') == getattr(self, '_dernier_oid', None):
            return
        self._dernier_oid = o.get('id')
        if o.get('action') == 'lache':
            # dans un fil à part : ne pas bloquer les autres messages (arrêt…) 1 s
            threading.Thread(target=self._lacher, args=(o.get('id'),), daemon=True).start()
            return
        if o.get('action') != 'attrape':
            return
        if self._verrou:
            self._say("Arrêt général actif. Dis reprends d'abord.")
            self._publier_fin(o.get('id'), 'refus', 'arrêt général actif')
            return
        with self._lock:
            if self._busy:
                self.get_logger().info('Deja en cours, ignore')
                occupe = True
            else:
                occupe = False
                self._busy = True
                self._abort = False
                self._ordre_id = o.get('id')
                self._resultat = ('echec', '')
        if occupe:
            self._publier_fin(o.get('id'), 'refus', 'saisie déjà en cours')
            return
        self._publier_fin(o.get('id'), 'recu')
        threading.Thread(target=self._run_sequence, daemon=True).start()

    def _publier_corr(self, calib):
        cm = 100.0 * float((calib or {}).get('survol_extra_m', 0.0))
        self.pub_corr.publish(String(data=json.dumps({'cm': round(cm, 1)})))

    def _corr_cb(self, msg):
        """{"delta_cm": 0.5} : + = le robot avance d'autant avant de descendre la pince."""
        try:
            delta = float(json.loads(msg.data).get('delta_cm', 0.0))
        except (ValueError, AttributeError, TypeError):
            return
        with self._lock:
            if self._busy:
                self._say("Réglage impossible pendant une saisie.")
                return
        try:
            with open(pick_calib.CALIB_PATH) as f:
                data = json.load(f)
            cm = 100.0 * float(data.get('survol_extra_m', 0.0)) + delta
            cm = max(-5.0, min(5.0, round(cm * 2) / 2.0))   # pas de 0,5 cm, ±5 cm
            data['survol_extra_m'] = round(cm / 100.0, 4)
            tmp = pick_calib.CALIB_PATH + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, pick_calib.CALIB_PATH)
        except (OSError, ValueError) as e:
            self.get_logger().error(f'Réglage de la prise impossible : {e}')
            return
        self.get_logger().info(f'Réglage de la prise : {cm:+.1f} cm')
        self._publier_corr(data)
        signe = 'plus ' if cm > 0 else ('moins ' if cm < 0 else '')
        self._say(f"Réglage {signe}{abs(cm):.1f} centimètre".replace('.', ','))

    def _lacher(self, oid):
        """« Lâche le cube » : ouvre la pince sur place (le bras ne bouge pas)."""
        with self._lock:
            occupe = self._busy
        if occupe:
            self._publier_fin(oid, 'refus', 'saisie en cours')
            return
        self._publier_fin(oid, 'recu')
        calib = pick_calib.load_calib() or {}
        ouvert = int(calib.get(pick_calib.KEY_GRIPPER_OPEN, pick_calib.DEFAULT_GRIPPER_OPEN))
        self._say("J'ouvre la pince.")
        self._move_servos({10: ouvert}, 0.8)
        self._publier_fin(oid, 'ok')

    def _publier_fin(self, oid, resultat, detail=''):
        if oid is None:
            return
        self.pub_fin.publish(String(data=json.dumps(
            {'id': oid, 'resultat': resultat, 'detail': detail}, ensure_ascii=False)))

    def _estop_cb(self, msg):
        """Arrêt général du gardien (ESPACE, bouton, « stop ») : interrompt la séquence."""
        self._verrou = bool(msg.data)
        if not msg.data:
            return
        with self._lock:
            running = self._busy
            if running:
                self._abort = True
        self._stop()
        if running:
            self.get_logger().warn('🛑 ARRET D\'URGENCE (gardien) - séquence interrompue')

    def _color_cb(self, msg):
        with self._lock:
            self._latest_color = msg
            self._color_stamp = time.monotonic()

    def _odom_cb(self, msg):
        with self._lock:
            self._odom_x = msg.pose.pose.position.x
            self._odom_y = msg.pose.pose.position.y
            q = msg.pose.pose.orientation
            self._odom_yaw = math.atan2(2.0 * (q.w * q.z + q.x * q.y),
                                        1.0 - 2.0 * (q.y * q.y + q.z * q.z))
            self._odom_stamp = time.monotonic()

    @staticmethod
    def _is_stop(text):
        return any(w in text for w in STOP_WORDS)

    @staticmethod
    def _is_trigger(text):
        if any(w in text for w in MISSION_WORDS):
            return False
        has_verb = any(v in text for v in TRIGGER_VERBS)
        has_object = any(o in text for o in TRIGGER_OBJECTS)
        return has_verb and has_object

    # ─── helpers ───

    def _say(self, text):
        self.get_logger().info(f'TTS: {text}')
        msg = String()
        msg.data = text
        self.tts_pub.publish(msg)

    def _stop(self):
        self.cmd_vel_pub.publish(Twist())

    def _odom_alive(self):
        with self._lock:
            return time.monotonic() - self._odom_stamp < ODOM_STALE_S

    def _get_red_cube(self, timeout=2.0):
        """Renvoie le plus gros cube rouge d'une détection RÉCENTE.
        Les messages reçus avant l'appel (+ COLOR_SETTLE_S) sont ignorés: ils
        proviennent d'images prises pendant le mouvement précédent et faisaient
        sur-corriger le robot (oscillations)."""
        fresh_after = time.monotonic() + COLOR_SETTLE_S
        deadline = time.time() + timeout
        best = None
        best_size = 0
        while time.time() < deadline and not self._abort:
            with self._lock:
                info = self._latest_color
                stamp = self._color_stamp
            if stamp < fresh_after:
                time.sleep(0.02)
                continue
            if info and len(info.data) > 0:
                reds = [c for c in info.data if c.color == TARGET_COLOR]
                # 16/11 : un gros objet rouge (150-270 px) était suivi à la place du
                # cube (65 px). On ignore ce qui est bien trop gros pour être le cube.
                tmax = getattr(self, '_taille_max', None)
                if tmax:
                    reds = [c for c in reds if (c.width + c.height) / 2.0 <= tmax]
                for c in reds:
                    size = c.width * c.height
                    if size > best_size:
                        best = c
                        best_size = size
                if best is not None:
                    return best
            time.sleep(0.05)
        return best

    def _turn_to(self, angle_rad, angular_speed=0.4):
        """Rotation: +angle = cube a droite -> tourne a droite (meme convention que v5).
        Rotation CHRONOMÉTRÉE (durée = angle / vitesse), comme la version validée
        le 30/10. La boucle sur le cap de l'odométrie (PR #3) a été essayée le
        09/11 : le robot tournait ~2,4x trop et oscillait sans jamais se centrer.
        L'odométrie est seulement mesurée et journalisée, pour diagnostic."""
        if abs(angle_rad) < TURN_DEADZONE:
            return
        duration = abs(angle_rad) / angular_speed
        twist = Twist()
        twist.angular.z = -math.copysign(angular_speed, angle_rad)
        odom_ok = self._odom_alive()
        with self._lock:
            prev_yaw = self._odom_yaw
        turned = 0.0
        start = time.time()
        while time.time() - start < duration and not self._abort:
            self.cmd_vel_pub.publish(twist)
            time.sleep(CMD_VEL_RATE)
            if odom_ok:
                with self._lock:
                    yaw = self._odom_yaw
                turned += abs(math.atan2(math.sin(yaw - prev_yaw), math.cos(yaw - prev_yaw)))
                prev_yaw = yaw
        self._stop()
        time.sleep(0.25)
        if odom_ok:
            with self._lock:
                yaw = self._odom_yaw
            turned += abs(math.atan2(math.sin(yaw - prev_yaw), math.cos(yaw - prev_yaw)))
            mesure = f'odom a mesuré {math.degrees(turned):.1f}°'
        else:
            mesure = 'odom absente'
        self.get_logger().info(
            f'  Rotation {math.degrees(angle_rad):+.1f}° (chrono {duration:.2f}s, {mesure})')

    def _drive(self, distance_m, linear_speed=0.08):
        """distance_m negatif = avance, positif = recule.
        Boucle fermee sur l'odometrie: la distance parcourue est EXACTE,
        independamment de la vitesse reelle des roues.
        Convention reellement observee (keypad web) : linear.x > 0 = AVANCE."""
        if abs(distance_m) < 0.005:
            return
        target = abs(distance_m)
        with self._lock:
            x0, y0 = self._odom_x, self._odom_y
        twist = Twist()
        twist.linear.x = linear_speed if distance_m < 0 else -linear_speed
        direction = 'Avance' if distance_m < 0 else 'Recule'
        self.get_logger().info(f'  {direction} {target*100:.1f}cm (boucle odom)')
        # marge x3 au cas ou l'odom decroche, + 2 s de securite
        nominal = target / linear_speed
        start = time.time()
        deadline = start + 3.0 * nominal + 2.0
        while time.time() < deadline and not self._abort:
            # Sans odom, la distance mesurée reste à 0: on roulerait jusqu'à
            # 3x la distance demandée. Repli sur la durée nominale.
            if not self._odom_alive() and time.time() - start >= nominal:
                self.get_logger().warn('  odom absente -> arret a la duree nominale')
                break
            with self._lock:
                x1, y1 = self._odom_x, self._odom_y
            traveled = math.hypot(x1 - x0, y1 - y0)
            if traveled >= target:
                break
            self.cmd_vel_pub.publish(twist)
            time.sleep(CMD_VEL_RATE)
        if not self._abort:
            with self._lock:
                x1, y1 = self._odom_x, self._odom_y
            traveled = math.hypot(x1 - x0, y1 - y0)
            self.get_logger().info(
                f'  odom: {traveled*100:.1f}cm parcourus (cible {target*100:.1f}cm)')
        self._stop()
        time.sleep(0.2)

    def _move_servos(self, positions, duration=1.0, wait=True):
        set_servo_position(
            self.servo_pub, duration,
            tuple((int(k), int(v)) for k, v in positions.items()))
        if wait:
            time.sleep(duration + 0.3)

    # ─── poignet (suivi caméra) ───

    def _poignet_borne(self, w):
        w_r = self._poignet_regard
        w = max(w_r - POIGNET_ECART_MAX, min(w_r + POIGNET_ECART_MAX, w))
        k = self._k_poignet
        # Une fois le sens connu : jamais plus « baissé » que la position de regard
        if k and (w - w_r) * k < 0:
            w = w_r
        return int(max(0, min(1000, round(w))))

    def _poignet_vers(self, w):
        """Renvoie False si le poignet est déjà en butée (rien n'a bougé)."""
        w = self._poignet_borne(w)
        if w == self._poignet:
            return False
        duree = 0.2 + abs(w - self._poignet) / 400.0
        self._move_servos({SERVO_POIGNET: w}, duree)
        self._poignet = w
        time.sleep(COLOR_SETTLE_S)
        return True

    def _mesurer_k(self, y0):
        """K = variation de y (px) par unité de poignet. 0.0 si mesure impossible."""
        w0 = self._poignet
        for d in (POIGNET_SONDE, -POIGNET_SONDE):
            self._poignet_vers(w0 + d)
            m = self._mesure_stable()
            if m is not None and abs(m[1] - y0) >= 6:
                k = (m[1] - y0) / float(self._poignet - w0)
                if 0.2 <= abs(k) <= 8.0:
                    self.get_logger().info(
                        f'  Poignet : K={k:+.2f} px/unité (y {y0:.0f} -> {m[1]:.0f})')
                    return k
            self._poignet_vers(w0)
        self.get_logger().warn('  Poignet : K non mesurable, suivi désactivé')
        return 0.0

    def _chercher_en_inclinant(self):
        """Cube invisible en position de regard : on incline le poignet pour le trouver."""
        w_r = self._poignet_regard
        for d in (60, -60, 120, -120, 180, -180):
            if self._abort:
                return None
            self._poignet_vers(w_r + d)
            cube = self._get_red_cube(timeout=1.0)
            if cube is not None:
                self.get_logger().info(f'  Cube trouvé poignet={self._poignet}')
                return cube
        self._poignet_vers(w_r)
        return None

    def _deplacer(self, avant_m, gauche_m, vitesse=SURVOL_VITESSE):
        """Petit déplacement (avant OU crabe gauche), boucle odométrie.
        Retourne la distance réellement parcourue, signée (m)."""
        en_avant = abs(avant_m) >= abs(gauche_m)
        dist = avant_m if en_avant else gauche_m
        if abs(dist) < 0.004:
            return 0.0
        with self._lock:
            x0, y0 = self._odom_x, self._odom_y
        t = Twist()
        if en_avant:
            t.linear.x = math.copysign(vitesse, avant_m)     # linear.x > 0 = avance
        else:
            t.linear.y = math.copysign(vitesse, gauche_m)    # linear.y > 0 = gauche
        nominal = abs(dist) / vitesse
        start = time.time()
        while time.time() - start < 3.0 * nominal + 2.0 and not self._abort:
            if not self._odom_alive() and time.time() - start >= nominal:
                break
            with self._lock:
                fait = math.hypot(self._odom_x - x0, self._odom_y - y0)
            if fait >= abs(dist):
                break
            self.cmd_vel_pub.publish(t)
            time.sleep(CMD_VEL_RATE)
        self._stop()
        time.sleep(0.3)
        with self._lock:
            fait = math.hypot(self._odom_x - x0, self._odom_y - y0)
        if not self._odom_alive():
            fait = abs(dist)
        return math.copysign(fait, dist)

    def _angle_cube(self, n=5):
        """Médiane de l'angle du cube (degrés, [-45, 45[), None si pas vu."""
        a = []
        for _ in range(n):
            c = self._get_red_cube(timeout=0.8)
            if c is not None:
                a.append(float(c.angle))
        if len(a) < 3:
            return None
        return sorted(a)[len(a) // 2]

    def _aligner_pince(self, base):
        """Retourne la position du moteur 5 qui met la pince dans l'axe du cube."""
        a0 = self._angle_cube()
        if a0 is None:
            self.get_logger().warn('  Alignement : angle du cube illisible, pince non tournée')
            return base
        if abs(a0) < ANGLE_MIN_DEG:
            self.get_logger().info(f'  Alignement : cube droit ({a0:+.0f}°)')
            return base
        self._move_servos({SERVO_ROT: base + ROT_SONDE}, 0.4)
        time.sleep(COLOR_SETTLE_S)
        a1 = self._angle_cube()
        if a1 is None:
            self._move_servos({SERVO_ROT: base}, 0.4)
            self.get_logger().warn('  Alignement : cube perdu pendant l\'essai, pince non tournée')
            return base
        d = (a1 - a0 + 45.0) % 90.0 - 45.0          # écart ramené dans [-45, 45[
        k = d / ROT_SONDE                             # degrés d'image par unité moteur
        if not 0.1 <= abs(k) <= 0.6:
            self._move_servos({SERVO_ROT: base}, 0.4)
            self.get_logger().warn(f'  Alignement : effet de la rotation incohérent '
                                   f'({a0:+.0f}° -> {a1:+.0f}°), pince non tournée')
            return base
        cible = int(round(base - a0 / k))
        cible = max(base - ROT_MAX, min(base + ROT_MAX, cible))
        self.get_logger().info(f'  Alignement : cube à {a0:+.0f}°, poignet {base} -> {cible} '
                               f'(k={k:+.2f}°/unité)')
        self._move_servos({SERVO_ROT: cible}, 0.5)
        return cible

    def _phase_survol(self, calib):
        """Bras en survol ; cube amené à (survol_x, survol_y) ; True = pince au-dessus."""
        pose = {int(k): v for k, v in calib[pick_calib.KEY_SURVOL].items()}
        pose[10] = int(calib.get(pick_calib.KEY_GRIPPER_OPEN, pick_calib.DEFAULT_GRIPPER_OPEN))
        sx = float(calib[pick_calib.KEY_SURVOL_X])
        sy = float(calib[pick_calib.KEY_SURVOL_Y])
        tol = max(SURVOL_TOL_PX, 2 * float(calib.get(pick_calib.KEY_SURVOL_NOISE, 1.0)))
        self.get_logger().info(f'Survol : bras {pose}, cube visé x={sx:.0f} y={sy:.0f}')
        self._move_servos(pose, 1.5)
        time.sleep(COLOR_SETTLE_S + 0.3)
        # En survol la caméra est plus près : cube ~83 px au point de prise
        self._taille_max = 220.0

        # Cube pas encore sous la caméra : on avance doucement en le cherchant
        m = self._mesure_stable()
        avance, avance_max = 0.0, float(calib.get(pick_calib.KEY_EXTRA, 0.10)) + 0.05
        while m is None and avance < avance_max and not self._abort:
            avance += abs(self._deplacer(SURVOL_RECHERCHE_PAS, 0.0))
            m = self._mesure_stable()
            self.get_logger().info(f'  survol : recherche, {avance*100:.0f} cm avancés, '
                                   f'{"vu" if m else "pas vu"}')
        if m is None:
            self.get_logger().warn('⚠️ Cube invisible en survol')
            return False

        g_av, g_ga = SURVOL_GAIN_INIT, SURVOL_GAIN_INIT   # px de y par m avancé ; px de x par m à gauche
        perdu, inversions, sens_prec = 0, 0, {}
        dernier = None
        for i in range(SURVOL_ITER):
            if self._abort:
                return False
            if m is None:
                m = self._mesure_stable()
            if m is None:
                perdu += 1
                if perdu >= MAX_LOST:
                    self.get_logger().warn('⚠️ Cube perdu en survol')
                    return False
                # Sorti par un bord (cible y=361 sur 400 : peu de marge) -> 1 cm en arrière
                if dernier is not None:
                    dx, dy = dernier[0] - sx, dernier[1] - sy
                    if abs(dy) >= abs(dx):
                        self._deplacer(-math.copysign(0.01, dy * g_av), 0.0)
                    else:
                        self._deplacer(0.0, -math.copysign(0.01, dx * g_ga))
                    self.get_logger().info('  survol : cube sorti de l\'image, retour 1 cm')
                continue
            perdu = 0
            x, y, _ = m
            dernier = (x, y)
            ex, ey = x - sx, y - sy
            tol_eff = tol * (1.5 if inversions >= 6 else 1)   # 16/11 : x2 dès 4 -> accepté à 20 px
            if abs(ex) <= tol_eff and abs(ey) <= tol_eff:
                self.get_logger().info(f'  [S{i+1}] ✅ Au-dessus du cube (x={x:.0f}, y={y:.0f})')
                return True
            # l'axe le plus en erreur d'abord
            if abs(ey) >= abs(ex) and abs(ey) > tol_eff:
                axe, gain, err = 'av', g_av, ey
            else:
                axe, gain, err = 'ga', g_ga, ex
            pmax = SURVOL_PAS_MAX if axe == 'av' else SURVOL_PAS_MAX_CRABE
            pas = max(-pmax, min(pmax, -err / gain))
            if abs(pas) < 0.005:
                pas = math.copysign(0.005, pas)
            sens = 1 if pas > 0 else -1
            if sens_prec.get(axe) and sens_prec[axe] != sens:
                inversions += 1
            sens_prec[axe] = sens
            self.get_logger().info(
                f'  [S{i+1}] x={x:.0f} y={y:.0f} -> {"avance" if axe == "av" else "crabe gauche"} '
                f'{pas*100:+.1f} cm (gain {gain:.0f})')
            fait = self._deplacer(pas, 0.0) if axe == 'av' else self._deplacer(0.0, pas)
            m2 = self._mesure_stable()
            # Gain appris : variation de pixels / déplacement réel
            if m2 is not None and abs(fait) >= 0.004:
                d = (m2[1] - y) if axe == 'av' else (m2[0] - x)
                if abs(d) >= 6:
                    g = d / fait
                    if 800 <= abs(g) <= 20000:
                        # moyenne avec l'ancien gain (même sens) : une mesure bruitée
                        # ne fait plus doubler le pas suivant
                        if axe == 'av':
                            g_av = g if g * g_av < 0 else 0.5 * (g + g_av)
                        else:
                            g_ga = g if g * g_ga < 0 else 0.5 * (g + g_ga)
            m = m2
        self.get_logger().warn('⏱️ Survol : max itérations')
        return False

    # ─── séquence ───

    def _mesure_stable(self, n=3):
        """Médiane de n détections successives (x, y, taille)."""
        xs, ys, tailles = [], [], []
        for _ in range(n):
            c = self._get_red_cube(timeout=1.0)
            if c is not None:
                xs.append(c.x); ys.append(c.y)
                tailles.append((c.width + c.height) / 2.0)
        if len(xs) < 2:
            return None
        med = lambda v: sorted(v)[len(v) // 2]
        return med(xs), med(ys), med(tailles)

    def _position_and_grip(self, calib):
        """Place le robot pour que le cube soit à la position de référence du réglage.

        Distance : guidée par la HAUTEUR du cube dans l'image (y), et non plus par sa
        taille. La caméra regarde le sol en plongée : y suit la distance au sol de près,
        alors que la taille dépend de l'orientation du cube (vu de biais = plus gros).
        Vu le 15/11 : arrêts « à la bonne taille » avec y = 26, 48 ou 90 pour 99 visé,
        pince tombée ~1,5 cm avant le cube 2 fois sur 3."""
        target_x = float(calib[pick_calib.KEY_TARGET_X])
        target_size = float(calib[pick_calib.KEY_TARGET_SIZE])
        target_y = calib.get(pick_calib.KEY_TARGET_Y)
        par_y = target_y is not None
        target_y = float(target_y) if par_y else 0.0
        noise = max(1.0, float(calib.get(pick_calib.KEY_NOISE, 1.0)))
        # Jamais plus fin que la plus petite rotation possible (TURN_DEADZONE ≈ 8,5 px) :
        # vu le 16/11, cube à 8 px du centre -> « centrage » demandé 60 fois mais rotation
        # trop petite donc ignorée -> robot bloqué puis « je n'ai pas réussi à me placer ».
        tol_x = max(TOL_X_PX, noise * 2, DEFAULT_FX * math.tan(TURN_DEADZONE) + 1.0)
        tol_d = max(TOL_Y_PX, noise * 2) if par_y else max(TOL_SIZE_PX, noise * 1.5)

        def erreur_distance(y, taille):
            # > 0 : cube trop loin, il faut avancer
            return (target_y - y) if par_y else (target_size - taille)

        w_r = self._poignet_regard
        lost = 0
        dernier_y = None
        sens_prec, inversions = 0, 0
        for i in range(MAX_ITER):
            if self._abort:
                return False
            cube = self._get_red_cube(timeout=1.5)
            if cube is None:
                lost += 1
                if lost >= MAX_LOST:
                    self.get_logger().warn('⚠️ Cube perdu')
                    return False
                # Poignet suivi actif : on va chercher le cube du côté où il est sorti
                k = self._k_poignet
                if par_y and k and dernier_y is not None:
                    if dernier_y < 200:
                        self._poignet_vers(self._poignet + math.copysign(40, k))
                    else:
                        self._poignet_vers(self._poignet - math.copysign(40, k))
                continue
            lost = 0

            x, y, size = cube.x, cube.y, (cube.width + cube.height) / 2.0
            dernier_y = y

            # ── Suivi par le poignet (seulement en mode y) ──
            if par_y:
                dw = self._poignet - w_r
                if self._k_poignet is None and (y < Y_HAUT or dw != 0):
                    self._k_poignet = self._mesurer_k(y)
                    continue
                k = self._k_poignet
                if not k and dw != 0:
                    self._poignet_vers(w_r)     # pas de suivi possible : regard fixe
                    continue
                if k:
                    y_eq = y - k * dw
                    if y < Y_HAUT:
                        pas = max(-POIGNET_PAS_MAX, min(POIGNET_PAS_MAX, (Y_SUIVI - y) / k))
                        self.get_logger().info(
                            f'  [{i+1}] y={y:.0f} -> caméra relevée (poignet {self._poignet} {pas:+.0f})')
                        if self._poignet_vers(self._poignet + pas):
                            continue
                    if dw != 0 and (y > Y_BAS or y_eq >= target_y - RETOUR_PX):
                        if y_eq >= target_y - RETOUR_PX:
                            cible = w_r
                        else:
                            pas = max(-POIGNET_PAS_MAX, min(POIGNET_PAS_MAX, (Y_SUIVI - y) / k))
                            cible = self._poignet + pas
                        self.get_logger().info(
                            f'  [{i+1}] y={y:.0f} (équiv. {y_eq:.0f}) -> caméra rabaissée '
                            f'(poignet -> {self._poignet_borne(cible)}, regard {w_r})')
                        if self._poignet_vers(cible):
                            continue
                    y = y_eq          # distance estimée comme en position de regard
                    dw = self._poignet - w_r
            else:
                dw = 0

            err_x = x - target_x
            err_d = erreur_distance(y, size)

            # Près du but (poignet en regard) : médiane de 3 images avant de décider
            if dw == 0 and abs(err_x) <= 2 * tol_x and abs(err_d) <= 2 * tol_d:
                m = self._mesure_stable()
                if m is not None:
                    x, y, size = m
                    err_x, err_d = x - target_x, erreur_distance(y, size)
                tol_d_eff = max(tol_d, TOL_OSCILLATION_PX) if (par_y and inversions >= 3) else tol_d
                if abs(err_x) <= tol_x and abs(err_d) <= tol_d_eff:
                    self.get_logger().info(
                        f'  [{i+1}] ✅ En position (x={x:.0f}, y={y:.0f}, taille={size:.0f}px ; '
                        f'visé x={target_x:.0f}, y={target_y:.0f}, taille={target_size:.0f})')
                    return True

            # 1. Centrage prioritaire
            if abs(err_x) > tol_x:
                self.get_logger().info(
                    f'  [{i+1}] x={x:.0f} y={y:.0f} taille={size:.0f} -> centrage')
                self._turn_to(math.atan2(err_x, DEFAULT_FX))
                continue

            # 2. Distance : pas proportionnel à l'écart, petit près du but ; recul si trop près
            gain = PX_Y_PAR_M if par_y else 350.0
            step = min(STEP_FORWARD_M, max(0.005, abs(err_d) / gain))
            vitesse = VITESSE_FINE if step < 0.02 else 0.08
            sens = 1 if err_d > 0 else -1
            if sens_prec and sens != sens_prec:
                inversions += 1
            sens_prec = sens
            if err_d > 0:
                self.get_logger().info(
                    f'  [{i+1}] x={x:.0f} y={y:.0f} taille={size:.0f} -> avance {step*100:.1f} cm')
                self._drive(-step, linear_speed=vitesse)
            else:
                step = min(step, 0.03)
                self.get_logger().info(
                    f'  [{i+1}] x={x:.0f} y={y:.0f} taille={size:.0f} -> recule {step*100:.1f} cm')
                self._drive(step, linear_speed=vitesse)

        self.get_logger().warn('⏱️ Positionnement: max iterations')
        return False

    def _grip(self, calib, rotation=None):
        servo_down = {int(k): v for k, v in calib[pick_calib.KEY_SERVO].items()}
        if rotation is not None:
            servo_down[SERVO_ROT] = int(rotation)
        arm_up = {int(k): v for k, v in calib.get(pick_calib.KEY_ARM_UP,
                                                   pick_calib.DEFAULT_UP).items()}
        gripper_open = int(calib.get(pick_calib.KEY_GRIPPER_OPEN,
                                     pick_calib.DEFAULT_GRIPPER_OPEN))
        gripper_close = min(pick_calib.GRIPPER_MAX,
                            int(calib.get(pick_calib.KEY_GRIPPER_CLOSE,
                                          pick_calib.DEFAULT_GRIPPER_CLOSE)))

        self.get_logger().info('  Prehension: descente aux positions apprises')
        down = dict(servo_down)
        down[10] = gripper_open
        self._move_servos(down, 1.5)
        if self._abort:
            return False

        time.sleep(0.4)   # stabilisation
        self.get_logger().info(f'  Prehension: fermeture pince ({gripper_close})')
        self._move_servos({10: gripper_close}, 0.8)
        if self._abort:
            return False

        self.get_logger().info('  Prehension: remontee')
        up = dict(arm_up)
        up[10] = gripper_close
        self._move_servos(up, 1.5)
        self.get_logger().info('  ✅ Prehension terminee')
        return True

    def _run_sequence(self):
        try:
            calib = pick_calib.load_calib()
            if not calib:
                calib = {
                    pick_calib.KEY_SERVO: dict(pick_calib.DEFAULT_DOWN),
                    pick_calib.KEY_TARGET_X: 320.0,
                    pick_calib.KEY_TARGET_Y: 200.0,
                    pick_calib.KEY_TARGET_SIZE: 90.0,
                    pick_calib.KEY_NOISE: 2.0,
                }
                self.get_logger().warn('Calibration absente: valeurs de secours (imprecis)')

            # La caméra est au poignet : ce qu'elle voit dépend de la position du bras.
            # La référence (taille 60 px…) a été mesurée bras HAUT, pince OUVERTE
            # (teach_pick_v6.py). On y remet le bras avant de chercher : avant, si le bras
            # avait été bougé au clavier, le cube sortait de l'image en approche (vu le 12/11).
            regard = {int(k): v for k, v in calib.get(pick_calib.KEY_ARM_UP,
                                                       pick_calib.DEFAULT_UP).items()}
            regard[10] = int(calib.get(pick_calib.KEY_GRIPPER_OPEN, pick_calib.DEFAULT_GRIPPER_OPEN))
            self.get_logger().info(f'Bras en position de regard : {regard}')
            self._move_servos(regard, 1.5)
            self._poignet_regard = int(regard.get(SERVO_POIGNET, 500))
            self._poignet = self._poignet_regard
            self._k_poignet = None      # mesuré pendant l'approche si besoin
            # Cube vu à 65 px à la référence ; plus près il grossit un peu (pas x2)
            self._taille_max = 1.8 * float(calib.get(pick_calib.KEY_TARGET_SIZE, 90.0))
            if self._abort:
                self._resultat = ('annule', 'arrêt')
                return
            time.sleep(COLOR_SETTLE_S + 0.3)   # images prises pendant le mouvement ignorées

            self._say("Je cherche le cube rouge.")
            cube = self._get_red_cube(timeout=DETECT_TIMEOUT)
            if cube is None and pick_calib.KEY_TARGET_Y in calib:
                cube = self._chercher_en_inclinant()
            if cube is None:
                self._say("Je ne vois pas de cube rouge. Place-le devant moi.")
                self._resultat = ('echec', 'pas de cube rouge en vue')
                return
            self.get_logger().info(
                f'Cube: ({cube.x},{cube.y}) {cube.width}x{cube.height}px')

            self._say("Je me place.")
            if not self._position_and_grip(calib):
                if self._abort:
                    self._say("Arrêt.")
                else:
                    self._say("Je n'ai pas reussi a me placer.")
                    self._resultat = ('echec', 'placement impossible')
                return

            if pick_calib.KEY_SURVOL in calib:
                if not self._phase_survol(calib):
                    if self._abort:
                        self._say("Arrêt.")
                    else:
                        self._say("Je n'ai pas reussi a me placer.")
                        self._resultat = ('echec', 'survol impossible')
                    return
                # Petite correction finale réglable (16/11 : pince 1 cm avant le cube)
                corr = float(calib.get('survol_extra_m', 0.0))
                if abs(corr) >= 0.004:
                    self.get_logger().info(f'Survol : correction finale {corr*100:+.1f} cm')
                    self._deplacer(corr, 0.0)
                extra = 0.0
                rotation = self._aligner_pince(
                    int(calib[pick_calib.KEY_SERVO].get(str(SERVO_ROT), 500)))
            else:
                rotation = None
                # Ancien mode : avance à l'aveugle référence -> point de prise
                extra = float(calib.get(pick_calib.KEY_EXTRA, 0.0))
            if extra > 0.005:
                self.get_logger().info(
                    f'Avance finale a l\'aveugle: {extra*100:.1f}cm (reference -> grip)')
                self._drive(-extra, linear_speed=VITESSE_FINE)
            if self._abort:
                self._say("Arrêt.")
                return

            self._say("J'y vais !")  # pas « attrape »/« cube »: le micro pourrait relancer la séquence
            if not self._grip(calib, rotation):
                self._say("Arrêt.")
                return
            self._say("Voilà, c'est fait !")
            self.get_logger().info('✅ Séquence terminée')
            self._resultat = ('ok', '')
        except Exception as e:
            self.get_logger().error(f'Erreur: {e}')
            import traceback
            traceback.print_exc()
            self._say("Désolé, il y a eu un problème.")
        finally:
            self._stop()
            with self._lock:
                annule = self._abort
                oid, self._ordre_id = self._ordre_id, None
                res, detail = self._resultat
                self._busy = False
                self._abort = False
            if annule and res != 'ok':
                res, detail = 'annule', 'arrêt'
            self._publier_fin(oid, res, detail)


def main(args=None):
    rclpy.init(args=args)
    node = PickAndPlaceV6()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.destroy_node()
        try:
            rclpy.shutdown()
        except Exception:
            pass


if __name__ == '__main__':
    main()
