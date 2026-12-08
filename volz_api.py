import aiohttp
from datetime import datetime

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
    
    async with aiohttp.ClientSession() as session:
        page = 1
        
        # === 1. BOUCLE POUR ASPIRER TOUS LES VOLS ===
        while True:
            # On demande la page correspondante à l'API
            payload["page"] = page
            
            try:
                async with session.post(url, json=payload, headers=headers) as response:
                    if response.status not in [200, 201]:
                        if page == 1:
                            text_err = await response.text()
                            return None, f"❌ Erreur API (Code {response.status})\n{text_err}"
                        else:
                            break # On a juste atteint la fin des pages silencieusement
                    
                    api_response = await response.json()
                    raw_data = api_response.get("data", [])
                    
                    if not raw_data:
                        break # Il n'y a plus aucun vol sur cette page
                        
                    # Sauvegarde des dictionnaires d'avions de cette page
                    new_aircrafts = api_response.get("dictionaries", {}).get("aircraft", {})
                    aircraft_dict.update(new_aircrafts)
                    
                    # Sécurité : On ajoute seulement les vols qu'on a pas encore vus
                    added_new = False
                    for flight in raw_data:
                        f_id = flight.get("id")
                        if f_id not in seen_ids:
                            seen_ids.add(f_id)
                            all_raw_data.append(flight)
                            added_new = True
                    
                    # Si l'API renvoie en boucle la page 1 ou qu'on atteint la limite, on s'arrête
                    if not added_new or page >= 10: 
                        break
                        
                    page += 1 # On passe à la page suivante !
                    
            except Exception as e:
                if page == 1:
                    return None, f"❌ Erreur de connexion : {str(e)}"
                break

    if not all_raw_data:
        return None, "❌ Aucun vol trouvé pour ces critères."

    # === 2. APPLICATION DE TON FILTRE SUR LE TOTAL DES VOLS ===
    filtered_data = []
    for flight in all_raw_data:
        itineraries = flight.get("itineraries", [])
        if not itineraries:
            continue
            
        first_segment = itineraries[0]["segments"][0]
        carrier = first_segment.get("carrier")

        # Filtre de la compagnie
        if airline_filter and carrier != airline_filter:
            continue
            
        # NOUVEAU : Filtre des horaires
        if time_range:
            dep_time_str = first_segment["departure"]["at"] # ex: "2026-07-25T08:45:00"
            flight_time = format_time(dep_time_str)         # Retourne "08:45"
            
            start_t, end_t = time_range
            
            # Si l'heure du vol n'est pas comprise dans l'intervalle, on ignore le vol
            if not (start_t <= flight_time <= end_t):
                continue

        filtered_data.append(flight)

    total_filtered = len(filtered_data)

    if total_filtered == 0:
         return None, f"❌ Aucun vol trouvé correspondant aux filtres (Compagnie: '{airline_filter}', Horaires: {time_range}) parmi les {len(all_raw_data)} vols existants."

    header_msg = f"✅ {total_filtered} vols filtrés (sur {len(all_raw_data)} vols analysés sur toutes les pages) !\n"
    
    formatted_flights = []
    
    # === 3. GÉNÉRATION DE TON AFFICHAGE UX ===
    for flight in filtered_data:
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
        currency = flight.get("price", {}).get("currency", "DZD")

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
        
        formatted_flights.append((float(price_ttc) if price_ttc != "N/A" else 0, msg))

    # On trie la liste filtrée par prix (du moins cher au plus cher) avant de la renvoyer !
    formatted_flights.sort(key=lambda x: x[0])

    return formatted_flights, header_msg