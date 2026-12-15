from __future__ import annotations
import hashlib, logging, math, time
from typing import Any, Iterable
from django.core.cache import cache
from django.utils import timezone
from .models import AIModel, ModelVersion, Prediction, FeatureVector, TrainingJob, AIRecommendation, MarketRegime, AnomalyEvent
from .constants import CONFIDENCE_LABELS
from .candlestick_features import FEATURE_NAMES, extract_candlestick_features
from .training_dataset import current_ai_feedback, current_strategy_signal_features, MODEL_FEATURE_NAMES
from .external_signals import current_external_signal_features
log=logging.getLogger(__name__)

def _num(v,default=0.0):
    try:
        result = float(v or 0)
        return result if math.isfinite(result) else default
    except (TypeError,ValueError,OverflowError):
        return default

def _decision(value):
    value=str(value or '').upper(); return {'UP':'BUY','LONG':'BUY','DOWN':'SELL','SHORT':'SELL','WAIT':'AVOID','HOLD':'AVOID','NO_MODELS':'AVOID','AI_ERROR':'AVOID','DO NOT TRADE':'AVOID'}.get(value,value if value in {'BUY','SELL','AVOID'} else 'AVOID')

class ConfidenceCalibrationService:
    def calibrate(self,probability:float,risk_score:float=0)->dict:
        score=max(0,min(100,probability*100-(risk_score*20))); label=next(label for threshold,label in reversed(CONFIDENCE_LABELS) if score>=threshold); return {'score':round(score,2),'label':label}

class FeatureEngineeringService:
    SOURCES=("market_data","technical_analysis","smart_money","strategy","risk","candlestick_price_action")
    def build_features(self,symbol:str,timeframe:str,context:dict[str,Any]|None=None)->dict[str,Any]:
        c=context or {}; md=c.get('market_data',{}); ind=c.get('indicators',{}); sm=c.get('smart_money',{}); risk=c.get('risk',{}); strat=c.get('strategy',{}); o,h,l,cl=map(lambda k:_num(md.get(k)),('open','high','low','close')); volatility=_num(md.get('volatility'),abs(h-l)/(cl or 1)); velocity=_num(md.get('price_velocity'),cl-o)
        features={'open':o,'high':h,'low':l,'close':cl,'spread':_num(md.get('spread')),'volatility':volatility,'price_velocity':velocity,'price_acceleration':_num(md.get('price_acceleration')),'candle_body':abs(cl-o),'candle_range':abs(h-l),'rsi':_num(ind.get('rsi',50)),'macd':_num(ind.get('macd')),'ema':_num(ind.get('ema',cl)),'sma':_num(ind.get('sma',cl)),'atr':_num(ind.get('atr',volatility)),'adx':_num(ind.get('adx')),'bollinger_width':_num(ind.get('bollinger_width')),'supertrend':_num(ind.get('supertrend')),'ichimoku_bias':_num(ind.get('ichimoku_bias')),'bos':int(bool(sm.get('bos'))),'choch':int(bool(sm.get('choch'))),'mss':int(bool(sm.get('mss'))),'order_blocks':_num(sm.get('order_blocks')),'fvg':_num(sm.get('fvg')),'liquidity':_num(sm.get('liquidity')),'premium_discount':_num(sm.get('premium_discount')),'institutional_bias':_num(sm.get('institutional_bias')),'confluence_score':_num(sm.get('confluence_score')),'drawdown':_num(risk.get('drawdown')),'exposure':_num(risk.get('exposure')),'margin':_num(risk.get('margin')),'portfolio_risk':_num(risk.get('portfolio_risk')),'volatility_risk':_num(risk.get('volatility_risk')),'strategy_confidence':_num(strat.get('confidence')),'win_rate':_num(strat.get('win_rate')),'historical_performance':_num(strat.get('historical_performance'))}
        candles=c.get('candles') or md.get('candles')
        features['_candlestick_features_available'] = False
        if candles and len(candles)>=60:
            try:
                features.update(extract_candlestick_features(candles[-60:]))
                features['_candlestick_features_available'] = True
            except Exception as exc:
                log.warning('Candlestick feature extraction failed',extra={'symbol':symbol,'error':str(exc)})
        else:
            # Keep the feature contract structurally complete, but mark these
            # placeholders unavailable; PredictionService must fail closed.
            features.update({name:0.0 for name in FEATURE_NAMES})
        return features

class FeatureStoreService:
    def store(self,symbol,timeframe,features):
        digest=hashlib.sha256(repr(sorted(features.items())).encode()).hexdigest(); obj,_=FeatureVector.objects.update_or_create(feature_hash=digest,defaults={'symbol':symbol,'timeframe':timeframe,'features':features}); cache.set(f'ai:features:{symbol}:{timeframe}',features,60); return obj
    def latest(self,symbol,timeframe):
        cached=cache.get(f'ai:features:{symbol}:{timeframe}')
        if cached:return cached
        obj=FeatureVector.objects.filter(symbol=symbol,timeframe=timeframe).order_by('-id').first(); return obj.features if obj else {}

class ModelRegistry:
    def active(self):return AIModel.objects.filter(status__in=['active','champion'],metadata__target_head__isnull=True).order_by('-accuracy','-created_at')
    def champion(self):return AIModel.objects.filter(status='champion',metadata__target_head__isnull=True).order_by('-accuracy').first() or self.active().first()
    def register(self,**kw):
        model=AIModel.objects.create(**kw); ModelVersion.objects.create(model=model,version=model.version,hyperparameters=kw.get('metadata',{})); return model

class ModelVersionService:
    def create_version(self,model,dataset='',feature_set=None,hyperparameters=None):return ModelVersion.objects.create(model=model,version=model.version,training_dataset=dataset,feature_set=feature_set or {},hyperparameters=hyperparameters or {})

class InferenceService:
    def _trained_ensemble(self,symbol,timeframe):
        try:
            from .ensemble_predictor import EnsemblePredictor; return EnsemblePredictor(symbol,timeframe)
        except Exception as exc:log.warning('AI ensemble unavailable',extra={'symbol':symbol,'error':str(exc)}); return None
    def infer(self,features,model=None,symbol=None,timeframe='M1'):
        ensemble=self._trained_ensemble(symbol,timeframe) if symbol else None
        if ensemble and (ensemble.models or getattr(ensemble, "head_models", {})):
            try:
                import numpy as np
                vector=np.array([[_num(features.get(name,0.0)) for name in MODEL_FEATURE_NAMES]],dtype=float)
                result=ensemble.predict(vector)
                if not ensemble.models:
                    # Independent heads may be available before the primary
                    # triple-barrier model has enough validated events. Surface
                    # those probabilities, but keep the trade decision at AVOID.
                    return {
                        'direction': 'AVOID', 'probability': 0.0,
                        'expected_return': 0.0, 'risk_score': 1.0,
                        'models_used': 0, 'model_types': [],
                        'source': 'advisory_prediction_heads_only',
                        'prediction_heads': result.get('prediction_heads', {}),
                        'prediction_heads_available': result.get('prediction_heads_available', []),
                        'consensus': {
                            'decision': 'AVOID', 'probability': 0.0,
                            'confidence': 0.0, 'models_used': 0,
                            'reason': 'primary_triple_barrier_consensus_model_unavailable',
                        },
                    }
                prob=float(result.get('probability',0))
                confidence=float(result.get('confidence',prob*100))
                agreement=float(result.get('agreement',0))
                disagreement=float(result.get('disagreement',0))
                models_used=int(result.get('models_used',0))
                if (
                    not all(math.isfinite(value) for value in (prob, confidence, agreement, disagreement))
                    or not 0 <= prob <= 1
                    or not 0 <= confidence <= 100
                    or not 0 <= agreement <= 1
                    or not 0 <= disagreement <= 1
                    or models_used < 1
                ):
                    return {'direction':'AVOID','probability':0.0,'expected_return':0.0,'risk_score':1.0,'models_used':0,'model_types':[],'source':'invalid_ensemble_output','consensus':{'decision':'AVOID','probability':0.0,'confidence':0.0,'models_used':0,'reason':'invalid_ensemble_output'}}
                direction=_decision(result.get('direction'))
                consensus={'decision':direction,'probability':round(prob,6),'confidence':round(confidence,2),'agreement':round(agreement,6),'disagreement':round(disagreement,6),'models_used':models_used,'model_types':result.get('model_types',[]),'method':result.get('method','weighted_average'),'model_outputs':result.get('model_outputs',result.get('predictions',[]))}
                return {'direction':direction,'probability':prob,'expected_return':0.0,'expected_return_available':False,'expected_return_source':'not_estimated_by_direction_classifier','risk_score':max(0,min(1,_num(features.get('portfolio_risk'))+_num(features.get('drawdown')))),'models_used':consensus['models_used'],'model_types':consensus['model_types'],'consensus':consensus,'source':'trained_ensemble','prediction_heads':result.get('prediction_heads',{}),'prediction_heads_available':result.get('prediction_heads_available',[])}
            except Exception as exc:log.exception('AI ensemble inference failed',extra={'symbol':symbol}); return {'direction':'AVOID','probability':0.0,'expected_return':0.0,'risk_score':1.0,'models_used':0,'error':str(exc),'source':'trained_ensemble','consensus':{'decision':'AVOID','probability':0.0,'confidence':0.0,'models_used':0,'reason':'ensemble_inference_error'}}
        return {'direction':'AVOID','probability':0.0,'expected_return':0.0,'risk_score':1.0,'models_used':0,'model_types':[],'source':'no_trained_model','consensus':{'decision':'AVOID','probability':0.0,'confidence':0.0,'models_used':0,'reason':'no_trained_model'}}

class MarketDataQualityService:
    """Fail-closed checks for point-in-time candle integrity and feed freshness."""

    TIMEFRAME_SECONDS = {"M1": 60, "M2": 120, "M5": 300, "M10": 600, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}

    def inspect(self, candles, timeframe="M1", market_data=None, now_epoch=None):
        import time
        rows = list(candles or [])
        issues = []
        if len(rows) < 60:
            issues.append("insufficient_candles")
        previous_epoch = None
        observed_epochs = []
        for index, row in enumerate(rows):
            try:
                o, h, low, close = (float(row[key]) for key in ("open", "high", "low", "close"))
                epoch = int(row["epoch"])
            except (KeyError, TypeError, ValueError, OverflowError):
                issues.append("invalid_ohlc_or_timestamp")
                continue
            if not all(math.isfinite(value) and value > 0 for value in (o, h, low, close)):
                issues.append("non_finite_or_non_positive_price")
            if h < max(o, close, low) or low > min(o, close, h):
                issues.append("invalid_ohlc_relationship")
            if previous_epoch is not None and epoch <= previous_epoch:
                issues.append("non_monotonic_candle_timestamps")
            if previous_epoch is not None and epoch > previous_epoch:
                observed_epochs.append(epoch - previous_epoch)
            previous_epoch = epoch
        if rows and previous_epoch is not None:
            now = int(now_epoch if now_epoch is not None else time.time())
            aliases = {"1M": "M1", "2M": "M2", "5M": "M5", "10M": "M10", "15M": "M15", "30M": "M30", "1H": "H1", "4H": "H4", "1D": "D1"}
            timeframe_key = aliases.get(str(timeframe or "M1").upper(), str(timeframe or "M1").upper())
            interval = self.TIMEFRAME_SECONDS.get(timeframe_key, 60)
            if any(gap > interval * 1.5 for gap in observed_epochs[-59:]):
                issues.append("candle_gap_detected")
            if previous_epoch > now + interval:
                issues.append("future_dated_candle")
            elif now - previous_epoch > max(interval * 3, 180):
                issues.append("stale_candle_feed")
        md = market_data or {}
        if md.get("age_seconds") is not None:
            try:
                age = float(md["age_seconds"])
                maximum = float(getattr(__import__("django.conf", fromlist=["settings"]).settings, "BROKER_MARKET_DATA_MAX_AGE_SECONDS", 30))
                if not math.isfinite(age) or age < 0 or age > maximum:
                    issues.append("stale_or_invalid_live_quote")
            except (TypeError, ValueError, OverflowError):
                issues.append("invalid_live_quote_age")
        unique = list(dict.fromkeys(issues))
        return {"healthy": not unique, "issues": unique, "candles_checked": len(rows), "latest_epoch": previous_epoch}


class PredictionService:
    def predict(self,symbol,timeframe,context=None,user=None):
        start=time.perf_counter()
        context=context or {}
        feats=FeatureEngineeringService().build_features(symbol,timeframe,context)
        candles=context.get('candles') or []
        data_quality = MarketDataQualityService().inspect(candles, timeframe, context.get('market_data'))
        market_regime = MarketRegimeService().classify(feats)
        anomaly_check = AnomalyDetectionService().inspect(feats, data_quality)
        before_epoch=candles[-1].get('epoch') if candles else None
        feedback_accuracy, feedback_return, feedback_count=current_ai_feedback(symbol,timeframe,before_epoch)
        signal_bias, signal_confidence, signal_count=current_strategy_signal_features(symbol,timeframe,before_epoch)
        feats['ai_feedback_accuracy']=feedback_accuracy
        feats['ai_feedback_mean_return']=feedback_return
        feats['ai_feedback_sample_count']=float(feedback_count)
        feats['strategy_signal_bias']=signal_bias
        feats['strategy_signal_confidence']=signal_confidence
        feats['strategy_signal_count']=float(signal_count)
        feats.update(current_external_signal_features(symbol, before_epoch))
        FeatureStoreService().store(symbol,timeframe,feats)
        # Training uses a complete 60-candle feature window. Refuse inference
        # on shorter history rather than padding missing market observations
        # with zeros and presenting the result as a genuine model prediction.
        if not data_quality["healthy"] or len(candles) < 60 or not feats.get('_candlestick_features_available', False):
            raw = {
                'direction': 'AVOID',
                'probability': 0.0,
                'expected_return': 0.0,
                'expected_return_available': False,
                'expected_return_source': 'not_estimated_by_direction_classifier',
                'risk_score': 1.0,
                'models_used': 0,
                'model_types': [],
                'source': 'market_data_unavailable' if not data_quality['healthy'] else 'insufficient_market_history',
                'consensus': {
                    'decision': 'AVOID',
                    'probability': 0.0,
                    'confidence': 0.0,
                    'models_used': 0,
                    'reason': 'market_data_quality_failed' if not data_quality['healthy'] else 'insufficient_market_history',
                    'data_quality': data_quality,
                    'required_candles': 60,
                    'available_candles': len(candles),
                    'feature_extraction_available': bool(feats.get('_candlestick_features_available', False)),
                },
            }
        else:
            raw=InferenceService().infer(feats,ModelRegistry().champion(),symbol,timeframe)
        consensus=raw.get('consensus',{})
        consensus_confidence=float(consensus.get('confidence',0.0) or 0.0)*100.0
        cal=ConfidenceCalibrationService().calibrate(raw['probability'],raw['risk_score'])
        model_features=list(MODEL_FEATURE_NAMES)
        # Persist the exact champion identity used for this symbol/timeframe with
        # the prediction, so later outcome metrics can be attributed to a model
        # version instead of only to an algorithm family.
        normalized_timeframe = {"M1":"1m","M2":"2m","M5":"5m","M10":"10m","M15":"15m","M30":"30m","H1":"1h","H4":"4h","D1":"1d"}.get(str(timeframe).upper(),str(timeframe).lower())
        champion = AIModel.objects.filter(
            name__startswith=f"{symbol}-{normalized_timeframe}-",
            status="champion",
            metadata__target_head__isnull=True,
        ).order_by("-created_at").first()
        effective_champion = champion if int(raw.get("models_used", 0) or 0) > 0 else None
        champion_drift = (
            str((effective_champion.metadata or {}).get("drift_status") or "not_measured")
            if effective_champion else "not_measured"
        )
        champion_feature_drift = (
            str((effective_champion.metadata or {}).get("feature_drift_status") or "not_measured")
            if effective_champion else "not_measured"
        )
        champion_dataset = (effective_champion.metadata or {}).get("dataset") or {} if effective_champion else {}
        evaluation_horizon = int(champion_dataset.get("vertical_horizon_candles") or 5)
        prediction = Prediction.objects.create(
            user=user,
            symbol=symbol,timeframe=timeframe,prediction=raw['direction'],probability=raw['probability'],
            confidence=round(consensus_confidence,2),expected_return=raw['expected_return'],risk_score=raw['risk_score'],
            payload={
                'latency_ms':(time.perf_counter()-start)*1000,'confidence_label':cal['label'],'model_confidence':round(consensus_confidence,2),'confidence_source':'ensemble_consensus',
                'models_used':raw.get('models_used',0),'model_types':raw.get('model_types',[]),
                'model_id': effective_champion.pk if effective_champion else None,
                'model_version': effective_champion.version if effective_champion else None,
                'model_algorithm': effective_champion.algorithm if effective_champion else None,
                'model_drift_status': champion_drift,
                'feature_drift_status': champion_feature_drift,
                'evaluation_horizon_candles': evaluation_horizon,
                'source':raw.get('source'),'data_quality':data_quality,'market_regime':market_regime,'anomaly_check':anomaly_check,'consensus':consensus,'feature_set':model_features,'expected_return_available':bool(raw.get('expected_return_available',False)),'expected_return_source':raw.get('expected_return_source','not_estimated_by_direction_classifier'),
                'price_action':{k:feats.get(k) for k in FEATURE_NAMES},
                'feature_values': feats,
                'prediction_heads': raw.get('prediction_heads', {}),
                'prediction_heads_available': raw.get('prediction_heads_available', []),
                'ai_feedback':{'accuracy':feedback_accuracy,'mean_return':feedback_return,'sample_count':feedback_count},
                'strategy_signal':{'bias':signal_bias,'confidence':signal_confidence,'sample_count':signal_count},
                'reference_price':float(candles[-1].get('close')) if candles and candles[-1].get('close') is not None else None,
            }
        )
        from .decision_tape import prediction_correlation_id, record_signal_event
        record_signal_event(
            event_type="prediction_generated", status="created",
            correlation_id=prediction_correlation_id(prediction), user=user,
            prediction=prediction, decision=prediction.prediction,
            reason=str((prediction.payload.get("consensus") or {}).get("reason") or ""),
            broker_latency_ms=(prediction.payload or {}).get("latency_ms"),
            payload={
                "symbol": symbol, "timeframe": timeframe,
                "probability": prediction.probability,
                "confidence": prediction.confidence,
                "models_used": (prediction.payload.get("consensus") or {}).get("models_used", 0),
                "prediction_heads": prediction.payload.get("prediction_heads", {}),
                "data_quality": prediction.payload.get("data_quality", {}),
            },
        )
        return prediction

class EnsembleService:
    def combine(self,predictions:Iterable[dict],method='weighted_average'):
        ps=list(predictions)
        if not ps:return {'decision':'AVOID','direction':'AVOID','probability':0.0,'confidence':0.0,'models_used':0,'method':method,'agreement':0.0}
        weights=[max(0.,_num(p.get('weight',1.),1.)) for p in ps]; total=sum(weights) or 1.; scores={'BUY':0.,'SELL':0.,'AVOID':0.}
        for p,w in zip(ps,weights):
            d=_decision(p.get('decision',p.get('direction'))); conf=max(0,min(1,_num(p.get('confidence',p.get('probability',0)))/(100 if _num(p.get('confidence',0))>1 else 1))); scores[d]+=w*conf
        normalized={k:v/total for k,v in scores.items()}; decision=max(normalized,key=normalized.get); agreement=normalized[decision]; confidence=agreement*100
        if agreement<.60:decision='AVOID'
        return {'decision':decision,'direction':decision,'probability':round(agreement if decision!='AVOID' else max(normalized.values()),6),'confidence':round(confidence,2),'models_used':len(ps),'method':method,'agreement':round(agreement,6),'scores':normalized}

class ExplainabilityService:
    def explain(self,features,prediction=None):
        vals={k:abs(_num(v)) for k,v in features.items() if isinstance(v,(int,float))}; total=sum(vals.values()) or 1; top=sorted(vals.items(),key=lambda kv:kv[1],reverse=True)[:12]; return {'feature_importance':{k:round(v/total,4) for k,v in top},'shap_values':{k:round(v/total,4) for k,v in top},'decision_factors':[k for k,_ in top],'explanation':'The explanation ranks quantitative market, candlestick, technical, strategy and risk features. A recommendation is actionable only when a trained model passes the configured confidence gate.','confidence_reasoning':'Confidence is calibrated from model probability and risk penalties.'}

class RecommendationService:
    MIN_CONFIDENCE=65.; MIN_MODELS=1; MIN_CONFLUENCE=.50; MAX_CHOP=.80
    def recommend(self,symbol,prediction,user=None):
        payload=prediction.payload or {}; consensus=payload.get('consensus') or {}; price_action=payload.get('price_action') or {}; decision=_decision(consensus.get('decision',prediction.prediction)); confidence=float(consensus.get('confidence',prediction.confidence) or 0); confidence=confidence*100.0 if 0.0 <= confidence <= 1.0 else confidence; models=int(consensus.get('models_used',payload.get('models_used',0)) or 0); confluence=_num(price_action.get('confluence_score')); chop=_num(price_action.get('chop_score')); alignment=_num(price_action.get('mtf_alignment'))
        strategy_signal = payload.get('strategy_signal') or {}
        strategy_bias = _num(strategy_signal.get('bias'))
        strategy_count = int(strategy_signal.get('sample_count', 0) or 0)
        strategy_direction = 'BUY' if strategy_bias > 0 else 'SELL' if strategy_bias < 0 else 'AVOID'
        data_quality = payload.get('data_quality') or {}
        market_regime = payload.get('market_regime') or {}
        anomaly_check = payload.get('anomaly_check') or {}
        data_unhealthy = data_quality.get('healthy') is not True
        regime_unfavorable = market_regime.get('regime') == 'volatile'
        anomaly_detected = anomaly_check.get('detected') is True
        strategy_unavailable = strategy_count < 1 or strategy_direction not in {'BUY', 'SELL'}
        strategy_conflict = not strategy_unavailable and strategy_direction != decision
        blocked=chop>self.MAX_CHOP or confluence<self.MIN_CONFLUENCE or (alignment==0 and abs(_num(price_action.get('trend_score')))>0.15) or data_unhealthy or regime_unfavorable or anomaly_detected or strategy_unavailable or strategy_conflict
        actionable=decision in {'BUY','SELL'} and confidence>=self.MIN_CONFIDENCE and models>=self.MIN_MODELS and not blocked
        rec=decision if actionable else 'WAIT'; risk='high' if prediction.risk_score>.6 else 'medium' if prediction.risk_score>.3 else 'low'; evidence={**payload,'consensus':{**consensus,'decision':decision,'confidence':confidence,'actionable':actionable},'strategy_confirmation':{'direction':strategy_direction,'sample_count':strategy_count,'conflict':strategy_conflict,'unavailable':strategy_unavailable},'data_quality_gate':data_quality,'market_regime_gate':market_regime,'anomaly_gate':anomaly_check,'price_action_gate':{'confluence':confluence,'chop':chop,'mtf_alignment':alignment,'blocked':blocked}}
        recommendation = AIRecommendation.objects.create(user=user,symbol=symbol,recommendation=rec,confidence=confidence,risk_level=risk,reason=f'{rec} based on ensemble consensus {decision}, {confidence:.1f}% confidence; strategy confirmation={strategy_direction}, data healthy={not data_unhealthy}, price-action confluence={confluence:.2f}, chop={chop:.2f}.',evidence=evidence)
        from .decision_tape import prediction_correlation_id, record_signal_event
        record_signal_event(
            event_type="recommendation_gate", status="approved" if actionable else "blocked",
            correlation_id=prediction_correlation_id(prediction), user=user,
            prediction=prediction, decision=rec, reason=recommendation.reason,
            payload={"recommendation_id": recommendation.pk, "confidence": confidence, "risk_level": risk,
                     "strategy_confirmation": evidence["strategy_confirmation"],
                     "data_quality_gate": data_quality, "market_regime_gate": market_regime,
                     "anomaly_gate": anomaly_check, "price_action_gate": evidence["price_action_gate"]},
        )
        return recommendation

class ConsensusDecisionGate:
    """Fail-closed execution gate shared with the advisory recommendation rules."""
    MIN_CONFIDENCE = 65.0
    MIN_CONFLUENCE = 0.50
    MAX_CHOP = 0.80

    def validate(self, prediction, intended_direction=None):
        payload = prediction.payload or {}
        consensus = payload.get("consensus") or {}
        decision = _decision(consensus.get("decision", prediction.prediction))
        confidence = float(consensus.get("confidence", prediction.confidence) or 0)
        confidence = confidence * 100.0 if 0.0 <= confidence <= 1.0 else confidence
        models = int(consensus.get("models_used", payload.get("models_used", 0)) or 0)
        price_action = payload.get("price_action") or {}
        confluence = _num(price_action.get("confluence_score"))
        chop = _num(price_action.get("chop_score"))
        strategy_signal = payload.get("strategy_signal") or {}
        strategy_bias = _num(strategy_signal.get("bias"))
        strategy_count = int(strategy_signal.get("sample_count", 0) or 0)
        strategy_direction = "BUY" if strategy_bias > 0 else "SELL" if strategy_bias < 0 else "AVOID"
        data_quality = payload.get("data_quality") or {}
        market_regime = payload.get("market_regime") or {}
        anomaly_check = payload.get("anomaly_check") or {}
        model_drift_status = str(payload.get("model_drift_status") or "not_measured").lower()
        feature_drift_status = str(payload.get("feature_drift_status") or "not_measured").lower()

        if model_drift_status == "degraded" or feature_drift_status == "degraded":
            return False, "Champion model performance or feature-population drift is degraded; AI execution is paused"
        if decision not in {"BUY", "SELL"}:
            return False, "Ensemble consensus is not actionable"
        if confidence < self.MIN_CONFIDENCE:
            return False, f"Ensemble confidence {confidence:.2f}% below {self.MIN_CONFIDENCE:.2f}% gate"
        if models < 1:
            return False, "No trained ensemble models available"
        if data_quality.get("healthy") is not True:
            return False, "Market data quality, candle continuity or freshness gate failed"
        if market_regime.get("regime") == "volatile":
            return False, "Volatility regime filter blocked execution"
        if anomaly_check.get("detected") is True:
            return False, "Market-data anomaly filter blocked execution"
        if confluence < self.MIN_CONFLUENCE:
            return False, "Price-action confluence below 0.50 gate"
        if chop > self.MAX_CHOP:
            return False, "Market is too choppy for the price-action gate"
        if strategy_count < 1 or strategy_direction not in {"BUY", "SELL"}:
            return False, "No timestamped built-in strategy confirmation is available"
        if strategy_direction != decision:
            return False, "Built-in strategy direction conflicts with AI consensus"
        if price_action.get("mtf_alignment") == 0 and abs(_num(price_action.get("trend_score"))) > 0.15:
            return False, "Multi-timeframe alignment conflicts with the current trend"
        if intended_direction and _decision(intended_direction) != decision:
            return False, "Order direction conflicts with ensemble consensus"
        return True, "Ensemble, strategy, market-data and price-action gates approved"

class MarketRegimeService:
    """Point-in-time regime classifier built from canonical price-action features."""

    def classify(self, features):
        volatility_ratio = max(0.0, _num(features.get("volatility_regime_ratio"), 1.0))
        short_volatility = max(0.0, _num(features.get("rolling_volatility_5")))
        long_volatility = max(0.0, _num(features.get("rolling_volatility_20")))
        trend = _num(features.get("trend_score"))
        chop = max(0.0, _num(features.get("chop_score")))
        aligned = _num(features.get("mtf_alignment")) == 1.0
        if volatility_ratio >= 4.0:
            regime = "volatile"
            confidence = min(99.0, 60.0 + (volatility_ratio - 4.0) * 5.0)
        elif abs(trend) >= 0.25 and aligned and chop < 0.65:
            regime = "strong_trend"
            confidence = min(95.0, 60.0 + abs(trend) * 50.0 + (0.65 - chop) * 20.0)
        elif long_volatility > 0 and short_volatility <= long_volatility * 0.5:
            regime = "low_volatility"
            confidence = min(90.0, 55.0 + (1.0 - min(short_volatility / long_volatility, 1.0)) * 30.0)
        else:
            regime = "sideways"
            confidence = min(90.0, 55.0 + chop * 35.0)
        return {
            "regime": regime,
            "confidence": round(float(confidence), 2),
            "volatility_ratio": round(volatility_ratio, 6),
            "trend_score": round(trend, 6),
            "chop_score": round(chop, 6),
            "classifier": "point_in_time_price_action_regime_v1",
        }

    def detect(self, symbol, features, user=None):
        result = self.classify(features)
        return MarketRegime.objects.create(
            user=user, symbol=symbol, regime=result["regime"],
            confidence=result["confidence"],
        )


class AnomalyDetectionService:
    """Flag stale/invalid feeds and unusually abrupt volatility expansion."""

    MAX_VOLATILITY_RATIO = 6.0

    def inspect(self, features, data_quality=None):
        quality = data_quality or {}
        reasons = []
        if quality.get("healthy") is not True:
            reasons.extend(quality.get("issues") or ["market_data_unhealthy"])
        volatility_ratio = max(0.0, _num(features.get("volatility_regime_ratio"), 0.0))
        if volatility_ratio >= self.MAX_VOLATILITY_RATIO:
            reasons.append("short_term_volatility_expansion")
        return {
            "detected": bool(reasons),
            "score": round(max(volatility_ratio, 1.0 if not quality.get("healthy", False) else 0.0), 6),
            "reasons": list(dict.fromkeys(reasons)),
            "thresholds": {"max_volatility_regime_ratio": self.MAX_VOLATILITY_RATIO},
        }

    def scan(self, symbol, features):
        result = self.inspect(features, {"healthy": True})
        if not result["detected"]:
            return None
        return AnomalyEvent.objects.create(
            symbol=symbol,
            anomaly_type="volatility_spike",
            score=result["score"],
            details={**features, "anomaly_check": result},
        )


class ExecutionQualityReviewService:
    """Summarize broker-confirmed fills without mixing account currencies."""

    CONFIRMED_STATUSES = {"executed", "filled"}

    @staticmethod
    def summarize_reports(reports):
        groups = {}
        total = 0
        unpriced = 0
        unconfirmed = 0
        for report in reports:
            order = report.order
            account = getattr(order, "account", None)
            currency = str(getattr(account, "currency", "") or "").strip().upper() or "UNKNOWN"
            symbol = str(getattr(order, "symbol", "") or "UNKNOWN").upper()
            key = (symbol, currency)
            group = groups.setdefault(key, {
                "symbol": symbol, "currency": currency, "fill_count": 0,
                "priced_fill_count": 0, "unconfirmed_count": 0,
                "adverse_slippage_bps_total": 0.0, "max_adverse_slippage_bps": 0.0,
                "fees_total": 0.0,
            })
            total += 1
            group["fill_count"] += 1
            status = str(getattr(report, "status", "") or "").lower()
            if status not in ExecutionQualityReviewService.CONFIRMED_STATUSES:
                group["unconfirmed_count"] += 1
                unconfirmed += 1
            requested = _num(getattr(report, "requested_price", None), float("nan"))
            executed = _num(getattr(report, "execution_price", None), float("nan"))
            direction = str(getattr(order, "direction", "") or "").lower()
            if (
                not math.isfinite(requested) or not math.isfinite(executed)
                or requested <= 0 or executed <= 0
                or direction not in {"buy", "long", "sell", "short"}
            ):
                unpriced += 1
            else:
                signed_bps = ((executed - requested) / requested) * 10000.0
                if direction in {"sell", "short"}:
                    signed_bps *= -1.0
                adverse_bps = max(0.0, signed_bps)
                group["priced_fill_count"] += 1
                group["adverse_slippage_bps_total"] += adverse_bps
                group["max_adverse_slippage_bps"] = max(group["max_adverse_slippage_bps"], adverse_bps)
            group["fees_total"] += max(0.0, _num(getattr(report, "fees", 0.0)))
        results = []
        for group in groups.values():
            priced = group.pop("priced_fill_count")
            total_slippage = group.pop("adverse_slippage_bps_total")
            group["average_adverse_slippage_bps"] = round(total_slippage / priced, 4) if priced else None
            group["max_adverse_slippage_bps"] = round(group["max_adverse_slippage_bps"], 4) if priced else None
            group["fees_total"] = round(group["fees_total"], 8)
            results.append(group)
        results.sort(key=lambda item: (item["symbol"], item["currency"]))
        return {
            "total_reports": total,
            "unconfirmed_reports": unconfirmed,
            "unpriced_reports": unpriced,
            "groups": results,
            "source": "broker.ExecutionReport",
            "currency_policy": "Fees are grouped by the broker account currency; unknown currencies are never inferred.",
        }

    def summarize(self, user, limit=200):
        from apps.brokers.models import ExecutionReport
        reports = list(
            ExecutionReport.objects.filter(order__user=user)
            .select_related("order", "order__account")
            .order_by("-created_at")[:max(1, min(int(limit), 500))]
        )
        return self.summarize_reports(reports)

class HyperparameterOptimizationService:
    """Run a real time-series search against a model's persisted data context."""

    def optimize(self, algorithm, search="random_search"):
        import numpy as np
        from django.db import transaction
        from sklearn.model_selection import GridSearchCV, RandomizedSearchCV, TimeSeriesSplit
        from .training import normalize_timeframe
        from .training_dataset import build_direction_dataset

        aliases = {
            "random_forest": "rf", "rf": "rf",
            "xgboost": "xgb", "xgb": "xgb",
            "lightgbm": "lgb", "lgb": "lgb",
        }
        key = str(algorithm or "").strip().lower()
        candidate = aliases.get(key)
        if candidate is None:
            return {"status": "skipped", "algorithm": key, "reason": "unsupported_algorithm"}
        model = AIModel.objects.filter(algorithm__in=(key, candidate)).order_by("-created_at").first()
        if model is None:
            return {"status": "skipped", "algorithm": key, "reason": "no_registered_model_context"}
        dataset_context = (model.metadata or {}).get("dataset") or {}
        symbol = dataset_context.get("symbol")
        timeframe_value = dataset_context.get("timeframe")
        if not symbol or not timeframe_value:
            return {"status": "skipped", "algorithm": key, "model_id": model.pk, "reason": "model_dataset_context_missing"}
        timeframe = normalize_timeframe(timeframe_value)
        dataset = build_direction_dataset(symbol, timeframe)
        if len(dataset.X) < 200 or len(np.unique(dataset.y)) < 2:
            return {"status": "skipped", "algorithm": key, "symbol": symbol, "timeframe": timeframe, "samples": len(dataset.X), "reason": "insufficient_labeled_market_data"}

        if candidate == "rf":
            from sklearn.ensemble import RandomForestClassifier
            estimator = RandomForestClassifier(random_state=42, n_jobs=1, class_weight="balanced")
            parameter_grid = {
                "n_estimators": [50, 100, 200],
                "max_depth": [5, 8, 12, None],
                "min_samples_leaf": [1, 2, 3],
                "max_features": ["sqrt", 0.5],
            }
        elif candidate == "xgb":
            try:
                from xgboost import XGBClassifier
            except ImportError:
                return {"status": "skipped", "algorithm": key, "reason": "xgboost_not_installed"}
            estimator = XGBClassifier(eval_metric="logloss", random_state=42, n_jobs=1)
            parameter_grid = {
                "n_estimators": [50, 100, 200], "max_depth": [3, 5, 7],
                "learning_rate": [0.03, 0.05, 0.1], "subsample": [0.8, 1.0],
            }
        else:
            try:
                from lightgbm import LGBMClassifier
            except ImportError:
                return {"status": "skipped", "algorithm": key, "reason": "lightgbm_not_installed"}
            estimator = LGBMClassifier(random_state=42, n_jobs=1, verbosity=-1)
            parameter_grid = {
                "n_estimators": [50, 100, 200], "max_depth": [3, 5, 7],
                "learning_rate": [0.03, 0.05, 0.1], "num_leaves": [15, 31, 63],
            }

        if search not in {"random_search", "grid_search"}:
            raise ValueError("search must be random_search or grid_search")
        cv = TimeSeriesSplit(n_splits=5)
        if search == "grid_search":
            # Bound the exhaustive grid to avoid unbounded worker runtimes.
            bounded_grid = {name: values[:2] for name, values in parameter_grid.items()}
            optimizer = GridSearchCV(estimator, bounded_grid, scoring="f1", cv=cv, n_jobs=1, refit=True, error_score="raise")
        else:
            optimizer = RandomizedSearchCV(
                estimator, parameter_grid, n_iter=8, scoring="f1", cv=cv,
                n_jobs=1, random_state=42, refit=True, error_score="raise",
            )
        optimizer.fit(dataset.X, dataset.y)
        score = float(optimizer.best_score_)
        if not np.isfinite(score):
            raise ValueError("Hyperparameter search returned a non-finite validation score")
        report = {
            "status": "completed", "algorithm": candidate, "search": search,
            "symbol": symbol, "timeframe": timeframe,
            "best_params": optimizer.best_params_, "best_score": round(score, 6),
            "scoring": "f1", "validation": "time_series_split_5", "samples": int(len(dataset.X)),
            "completed_at": timezone.now().isoformat(),
            "model_updated": False,
        }
        with transaction.atomic():
            model.metadata = {**(model.metadata or {}), "hyperparameter_optimization": report}
            model.save(update_fields=["metadata"])
            version = model.versions.order_by("-created_at").first()
            if version:
                version.hyperparameters = {
                    **(version.hyperparameters or {}),
                    "optimization_report": report,
                }
                version.save(update_fields=["hyperparameters"])
        return {**report, "model_id": model.pk}


class TrainingService:
    def train(self, model=None, mode="manual", symbol=None, timeframe="M1", min_accuracy=.52, round_trip_cost_bps=0.0):
        from .training import MarketModelTrainer, normalize_timeframe

        trainer = MarketModelTrainer()
        started = timezone.now()
        if symbol:
            try:
                trainer.train_symbol(symbol, timeframe, min_accuracy, round_trip_cost_bps)
                job = TrainingJob.objects.filter(
                    metrics__symbol=symbol, started_at__gte=started,
                ).order_by("-started_at").first()
                if job is not None and job.status == "completed":
                    return job
                raise RuntimeError("Training finished without a persisted completed job")
            except Exception as exc:
                finished = timezone.now()
                return TrainingJob.objects.create(
                    status="failed", started_at=started, completed_at=finished,
                    duration=(finished - started).total_seconds(),
                    metrics={"mode": mode, "symbol": symbol, "timeframe": str(timeframe),
                             "status": "failed", "error": str(exc)},
                )

        results = trainer.train_active_symbols(timeframe, min_accuracy, round_trip_cost_bps)
        succeeded = {
            name: result for name, result in results.items()
            if isinstance(result, dict) and result.get("status") != "skipped" and "accuracy" in result
        }
        finished = timezone.now()
        batch_status = "completed" if succeeded else "failed"
        return TrainingJob.objects.create(
            status=batch_status, started_at=started, completed_at=finished,
            duration=(finished - started).total_seconds(),
            metrics={
                "mode": mode, "status": batch_status, "timeframe": normalize_timeframe(timeframe),
                "round_trip_cost_bps": float(round_trip_cost_bps), "cost_assumption_source": "administrator_supplied_estimate",
                "symbols_total": len(results), "trained": len(succeeded),
                "skipped": len(results) - len(succeeded), "results": results,
                "feature_set": list(FEATURE_NAMES),
                "message": "Validated models were trained." if succeeded else "No symbol produced a model that passed the training and validation gates.",
            },
        )
class AIRiskAdvisor:
    def advise(self,prediction):return {'risk_score':prediction.risk_score,'action':'REDUCE RISK' if prediction.risk_score>.6 else 'MAINTAIN'}
class AIStrategyAdvisor:
    def advise(self,prediction):return {'strategy_bias':prediction.prediction,'confidence':prediction.confidence,'note':'AI assists but does not replace the configured strategy and risk engine.'}
class AIEngine:
    def analyze(self,symbol,timeframe='M1',context=None,user=None):
        p = PredictionService().predict(symbol, timeframe, context, user=user)
        features = (p.payload or {}).get("feature_values")
        if not isinstance(features, dict) or not features:
            features = FeatureEngineeringService().build_features(symbol, timeframe, context)
        return {
            "prediction": p,
            "recommendation": RecommendationService().recommend(symbol, p, user=user),
            "regime": MarketRegimeService().detect(symbol, features, user=user),
            "explainability": ExplainabilityService().explain(features, p),
        }
