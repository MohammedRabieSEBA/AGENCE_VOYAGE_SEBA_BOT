import aiohttp
import asyncio
import copy
import logging
import math
import json
from contextvars import ContextVar
from datetime import datetime
from backend.config import http_timeout

logger = logging.getLogger(__name__)
request_guard = ContextVar("volz_monitoring_request_guard", default=None)


class SearchError(Exception):
    """The search did not complete successfully."""


class Price(float):
    def __new__(cls, value, currency):
        obj = super().__new__(cls, value)
        obj.currency = currency
        return obj


class FlightResult(tuple):
    def __new__(cls, price, message, fingerprint):
        obj = super().__new__(cls, (price, message))
        obj.fingerprint = fingerprint
        return obj

def format_time(datetime_str):
    return datetime.strptime(datetime_str, "%Y-%m-%dT%H:%M:%S").strftime("%H:%M")

def format_date_display(datetime_str):
    return datetime.strptime(datetime_str, "%Y-%m-%dT%H:%M:%S").strftime("%d/%m/%Y")

async def search_flights(payload, airline_filter="",time_range=None):
    url = "https://api.volz.app/v1/flight/availability"
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    }

    all_raw_data = []     # Va contenir TOUS les vols de toutes les pages
    aircraft_dict = {}    # Va stocker la traduction de tous les avions
    seen_ids = set()      # Pour éviter les doublons
    
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=http_timeout())) as session:
        page = 1
        
        # === 1. BOUCLE POUR ASPIRER TOUS LES VOLS ===
        while True:
            # On demande la page correspondante à l'API
            page_payload = copy.deepcopy(payload)
            page_payload["page"] = page
            
            try:
                guard = request_guard.get()
                if guard is not None:
                    await guard()
                async with session.post(url, json=page_payload, headers=headers) as response:
                    if response.status not in [200, 201]:
                        logger.warning("VOLZ returned HTTP %s on page %s", response.status, page)
                        raise SearchError("VOLZ request failed")
                    
                    api_response = await response.json()
                    if not isinstance(api_response, dict) or not isinstance(api_response.get("data"), list):
                        raise SearchError("Invalid VOLZ response")
                    raw_data = api_response["data"]
                    
                    if not raw_data:
                        break # Il n'y a plus aucun vol sur cette page
                        
                    # Sauvegarde des dictionnaires d'avions de cette page
                    dictionaries = api_response.get("dictionaries") or {}
                    new_aircrafts = dictionaries.get("aircraft", {}) if isinstance(dictionaries, dict) else {}
                    if isinstance(new_aircrafts, dict):
                        aircraft_dict.update(new_aircrafts)
                    
                    # Sécurité : On ajoute seulement les vols qu'on a pas encore vus
                    added_new = False
                    for flight in raw_data:
                        if not isinstance(flight, dict):
                            continue
                        f_id = flight.get("id")
                        if f_id is None:
                            all_raw_data.append(flight)
                            added_new = True
                            continue
                        if f_id not in seen_ids:
                            seen_ids.add(f_id)
                            all_raw_data.append(flight)
                            added_new = True
                    
                    # Si l'API renvoie en boucle la page 1 ou qu'on atteint la limite, on s'arrête
                    if not added_new or page >= 10: 
                        break
                        
                    page += 1 # On passe à la page suivante !
                    
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                logger.warning("VOLZ request failed on page %s (%s)", page, type(exc).__name__)
                raise SearchError("VOLZ request failed") from None

    if not all_raw_data:
        return None, "❌ Aucun vol trouvé pour ces critères."

    # === 2. APPLICATION DE TON FILTRE SUR LE TOTAL DES VOLS ===
    filtered_data = []
    for flight in all_raw_data:
        itineraries = flight.get("itineraries", [])
        if not itineraries:
            continue
            
        try:
            first_segment = itineraries[0]["segments"][0]
            carrier = first_segment.get("carrier")

        # Filtre de la compagnie
            if airline_filter and carrier != airline_filter:
                continue
            
        # NOUVEAU : Filtre des horaires
            if time_range:
                dep_time_str = first_segment["departure"]["at"]
                flight_time = format_time(dep_time_str)
            
                start_t, end_t = time_range
            
            # Si l'heure du vol n'est pas comprise dans l'intervalle, on ignore le vol
                if not (start_t <= flight_time <= end_t):
                    continue
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            logger.warning("Skipping malformed flight during filtering")
            continue

        filtered_data.append(flight)

    total_filtered = len(filtered_data)

    if total_filtered == 0:
         return None, f"❌ Aucun vol trouvé correspondant aux filtres (Compagnie: '{airline_filter}', Horaires: {time_range}) parmi les {len(all_raw_data)} vols existants."

    header_msg = f"✅ {total_filtered} vols filtrés (sur {len(all_raw_data)} vols analysés sur toutes les pages) !\n"
    
    formatted_flights = []
    
    # === 3. GÉNÉRATION DE TON AFFICHAGE UX ===
    for flight in filtered_data:
        try:
            itineraries = flight.get("itineraries", [])
            first_segment = itineraries[0]["segments"][0]
            carrier = first_segment.get("carrier")
        
            segment_classes = {}
            baggage_included = False
        
            try:
                fare_details = flight["travelerPricings"][0]["fareDetailsBySegment"]
                for fare in fare_details:
                    seg_id = fare.get("segmentId")
                    segment_classes[seg_id] = {
                        "class": fare.get("class", "N/A"),
                        "cabin": fare.get("cabin", "N/A")
                    }
            
                bag_quantity = fare_details[0].get("includedCheckedBags", {}).get("quantity", 0)
                if bag_quantity > 0:
                    baggage_included = True
            except (IndexError, KeyError):
                pass
        
            baggage_text = "✅ Bagage Inclus" if baggage_included else "❌ Bagage Non Inclus"
            price_ttc = flight.get("price", {}).get("acTotal", "N/A")
            currency = flight.get("price", {}).get("currency") or "N/A"

            msg = f"✈️  COMPAGNIE: {carrier}  |  {baggage_text}\n"
            msg += f"💰 MONTANT TTC : {price_ttc} {currency}\n"
        
            for idx, itinerary in enumerate(itineraries):
                segments = itinerary.get("segments", [])
                num_stops = itinerary.get("numOfStops", 0)
            
                route_list = [segments[0]["departure"]["iataCode"]]
                aircrafts = []
                cabins = []
                booking_classes = []
            
                for seg in segments:
                    route_list.append(seg['arrival']['iataCode'])
                
                    ac_code = seg.get("aircraft", "N/A")
                    ac_name = aircraft_dict.get(ac_code, ac_code)
                    aircrafts.append(ac_name)
                
                    seg_id = seg.get("id")
                    fare_info = segment_classes.get(seg_id, {})
                
                    c_class = fare_info.get("cabin", "N/A")
                    b_class = fare_info.get("class", "N/A")
                
                    if c_class not in cabins: cabins.append(c_class)
                    if b_class not in booking_classes: booking_classes.append(b_class)
            
                route = " ➔ ".join(route_list)
                aircraft_str = " / ".join(aircrafts)
                cabin_str = " / ".join(cabins)
                b_class_str = " / ".join(booking_classes)
            
                dep_time_str = segments[0]["departure"]["at"]
                arr_time_str = segments[-1]["arrival"]["at"]
            
                date_display = format_date_display(dep_time_str)
                time_departure = format_time(dep_time_str)
                time_arrival = format_time(arr_time_str)
            
                label = "ALLER" if idx == 0 else "RETOUR"
                msg += f"\n   [{label}] {route}\n"
                msg += f"   📅 {date_display} | DEPART {time_departure} ➔ ARRIVEE {time_arrival}\n"
                msg += f"   💺 CLASSE : {cabin_str} (Booking Class: {b_class_str})\n"
                msg += f"   🛩️  APPAREIL : {aircraft_str}\n"
            
                if num_stops > 0:
                    msg += f"   🔄 Escal(s) : {num_stops}\n"
                else:
                    msg += "   🟢 Vol Direct\n"
        
            try:
                if isinstance(price_ttc, bool):
                    raise ValueError
                numeric_price = float(price_ttc)
                if not math.isfinite(numeric_price) or numeric_price < 0:
                    raise ValueError
                numeric_price = Price(numeric_price, currency)
            except (TypeError, ValueError):
                numeric_price = None
            fingerprint = json.dumps(flight, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            formatted_flights.append(FlightResult(numeric_price, msg, fingerprint))

        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            logger.warning("Skipping malformed flight during formatting")
            continue

    # On trie la liste filtrée par prix (du moins cher au plus cher) avant de la renvoyer !
    if not formatted_flights:
        return None, "❌ Aucun vol exploitable trouvé pour ces critères."
    formatted_flights.sort(key=lambda x: (
        0 if x[0] is not None and x[0].currency == "DZD" else 1,
        float(x[0]) if x[0] is not None and x[0].currency == "DZD" else 0))

    return formatted_flights, header_msg
