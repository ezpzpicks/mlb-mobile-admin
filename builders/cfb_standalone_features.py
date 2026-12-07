"""Chronological FBS drive and matchup features for the frozen standalone model."""
import numpy as np
import pandas as pd

DAY = 86400
RATE_FEATURES = ("ppd", "field", "drive_secs", "drive_plays", "pass_share", "pass_yards",
                 "rush_yards", "drive_explosive", "pass_explosive", "rush_explosive",
                 "turnover", "first_down", "drive_finish", "def_starts")


def make_side_rows(games, tables):
    pairs = []
    for side, other, venue in (("away", "home", -1), ("home", "away", 1)):
        select = games[["gid", "season", "week", "tip", "day", "home_advantage", "fbs", "neutral",
                        f"{side}_id", f"{other}_id", f"{side}_reg", f"{side}_score"]].copy()
        select.columns = ["gid","season","week","tip","day","home_advantage","fbs","neutral",
                          "team","opponent","reg_score","score"]
        select["venue_sign"] = venue * select["home_advantage"]
        select["side"] = side
        pairs.append(select)
    sides = pd.concat(pairs, ignore_index=True)
    d = tables["drives"].copy()
    d = d.dropna(subset=["team_id"]).copy()
    d["team"] = d.team_id.astype("int64").astype(str)
    d["gid"] = d.game_id.astype(str)
    d = d.merge(sides[["gid","team","side"]], on=["gid","team"], validate="many_to_one")
    d = d[d.start_period.between(1,4) & d.offensive_plays.gt(0) & ~d.result.isin(
        ["END OF HALF","END OF GAME","END OF QUARTER","KICKOFF"])].copy()
    d["points"] = np.select([d.result.isin(["TD","END OF HALF TD"]),d.result.eq("FG")],[7,3],default=0)
    d["own_start"] = np.where(d.side.eq("home"),d.start_yard_line,100-d.start_yard_line)
    d["own_start"] = d["own_start"].where(d["own_start"].between(1,99))
    d["turnover"] = d.result.isin(["INT","FUMBLE","INT TD","FUMBLE TD","FUMBLE RETURN TD"]).astype(float)
    d["explosive"] = (d.yards >= 35).astype(float)
    d["first_down"] = (d.yards >= 10).astype(float)
    d["finish"] = ((d.own_start + d.yards >= 60) | d.points.gt(0)).astype(float)
    clock = d.time_elapsed.str.split(":",expand=True).apply(pd.to_numeric,errors="coerce")
    d["seconds"] = (clock[0]*60 + clock[1]).where(lambda a:a.between(0,900))
    metrics = d.groupby(["gid","team"],as_index=False).agg(
        drives=("offensive_plays","size"),drive_plays=("offensive_plays","mean"),drive_secs=("seconds","mean"),
        ppd=("points","mean"),field=("own_start","mean"),turnover=("turnover","mean"),
        drive_explosive=("explosive","mean"),first_down=("first_down","mean"),drive_finish=("finish","mean"))
    sides = sides.merge(metrics,on=["gid","team"],how="left",validate="one_to_one")
    box_columns = ["game_id", "team_id", "yardsPerPass", "yardsPerRushAttempt", "completionAttempts", "rushingAttempts"]
    bx = tables["team_box"][box_columns].copy()
    bx["gid"]=bx.game_id.astype(str)
    bx["team"]=bx.team_id.astype(str)
    att=pd.to_numeric(bx.completionAttempts.str.extract(r"(\d+)\s*$")[0],errors="coerce")
    rush=pd.to_numeric(bx.rushingAttempts,errors="coerce")
    bx["pass_share"]=att/(att+rush)
    bx["pass_yards"]=pd.to_numeric(bx.yardsPerPass,errors="coerce")
    bx["rush_yards"]=pd.to_numeric(bx.yardsPerRushAttempt,errors="coerce")
    sides=sides.merge(bx[["gid","team","pass_share","pass_yards","rush_yards"]],on=["gid","team"],how="left",validate="one_to_one")
    a = tables["adv_team"][["game_id", "pos_team_id", "EPA_explosive_passing_rate", "EPA_explosive_rushing_rate"]].copy()
    a["gid"]=a.game_id.astype(str)
    a["team"]=a.pos_team_id.astype(str)
    sides=sides.merge(a[["gid","team","EPA_explosive_passing_rate","EPA_explosive_rushing_rate"]].rename(columns={
        "EPA_explosive_passing_rate":"pass_explosive","EPA_explosive_rushing_rate":"rush_explosive"}),
        on=["gid","team"],how="left",validate="one_to_one")
    opposite=sides[["gid","team","drives","field"]].rename(columns={"team":"opponent","drives":"opp_drives","field":"def_starts"})
    sides=sides.merge(opposite,on=["gid","opponent"],how="left",validate="one_to_one")
    good=sides.drives.between(4,23)&sides.opp_drives.between(4,23)&((sides.drives-sides.opp_drives).abs()<=3)
    sides.loc[~good,["drives","ppd","field","def_starts","drive_plays","drive_secs","turnover","drive_finish","drive_explosive","first_down"]]=np.nan
    sides["pace"]=(sides.drives+sides.opp_drives.where(good))/2
    d=d.merge(sides[["gid","team","drives"]],on=["gid","team"],validate="many_to_one")
    d=d[d.drives.notna() & d.own_start.notna()].copy()
    d["x"]=d.own_start.clip(6,83)
    d["x2"]=d.x**2
    d["xy"]=d.x*d.points
    position_fit=d.groupby("gid",as_index=False).agg(n=("points","size"),x=("x","sum"),y=("points","sum"),x2=("x2","sum"),xy=("xy","sum"))
    return sides,position_fit


def shrink_averages(frame, columns, w, prior_weight):
    defaults = frame[columns].mean().fillna(0)
    values=frame[columns].to_numpy(dtype=float)
    good=np.isfinite(values)
    weighted=pd.DataFrame(np.nan_to_num(values)*w[:,None],columns=columns).assign(team=frame.team.to_numpy())
    denom=pd.DataFrame(good*w[:,None],columns=columns).assign(team=frame.team.to_numpy())
    out=(weighted.groupby("team").sum()+defaults*prior_weight)/(denom.groupby("team").sum()+prior_weight)
    return out, defaults


def team_ratings(frame, responses, weight, penalty, team_ids):
    """Additive offense and opponent-defense effects with a shared intercept."""
    n=len(team_ids)
    indices={team:i for i,team in enumerate(team_ids)}
    x=np.array([indices[i] for i in frame.team])
    z=np.array([indices[i]+n for i in frame.opponent])
    ratings={}
    for name, (y, venue_prior) in responses.items():
        ok=np.isfinite(y)
        xx,zz,ww=x[ok],z[ok],weight[ok]
        if not len(ww):
            continue
        adjusted=np.asarray(y)[ok] - venue_prior*frame.venue_sign.to_numpy()[ok]
        center=np.average(adjusted,weights=ww)
        system=np.eye(2*n)*penalty
        rhs=np.zeros(2*n)
        for a,b in ((xx,xx),(zz,zz),(xx,zz),(zz,xx)):
            np.add.at(system,(a,b),ww)
        np.add.at(rhs,xx,ww*(adjusted-center))
        np.add.at(rhs,zz,ww*(adjusted-center))
        values=np.linalg.solve(system,rhs)
        ratings[name]=(center,values,venue_prior)
    def point(name, own, other, site):
        center, coef, venue_prior=ratings.get(name, ({"rate":2.2,"field_rate":2.2,"score":26.0}[name],np.zeros(2*n),responses[name][1]))
        return center+coef[indices[own]]+coef[n+indices[other]]+site*venue_prior
    return point


def rate_features(games, sides, field, weekly_ratings, *, targets=None, before=None):
    games=games[games.fbs].sort_values("tip").copy()
    sides=sides[sides.fbs].sort_values("tip").copy()
    ends=sides.groupby("season").tip.max().to_dict()
    years=sides.season.to_numpy()
    tips=sides.tip.to_numpy()
    ext = weekly_ratings.copy()
    ext["team"]=ext.team_id.astype("int64").astype(str)
    # Check the provider's through-week data against actual eligible game counts.
    previous_days=games.groupby(["season","week"]).tip.max().to_dict()
    keys=sorted(set(sides.team) | set(games.away_id) | set(games.home_id))
    output=[]
    for (year, week), group in games.groupby(["season","week"],sort=True):
        selected = group if targets is None else group[group.gid.isin(targets)]
        if selected.empty:
            continue
        decision = float(group.tip.min())
        if before is not None:
            decision = min(decision, before)
        prior=(tips+8*3600<decision)&(years>=year-1)&((years<year)|(sides.week.to_numpy()<week))
        past=sides[prior].copy()
        if past.empty:
            continue
        # Fixed carryover weight and time decay. Every coefficient uses earlier games.
        age=np.where(past.season.eq(year),(decision-past.tip)/DAY,
            (ends.get(year-1,decision)-past.tip)/DAY)
        weights=np.where(past.season.eq(year),1.,.40)*np.exp2(-age/55)
        summit=field[field.gid.isin(past.gid)].sum(numeric_only=True)
        w=max(1.,summit.n)
        xbar=summit.x/w
        # Prior equivalent to 800 possessions at weak field-position separation.
        slope=(summit.xy-xbar*summit.y+8000*.045)/(summit.x2-xbar*summit.x+8000)
        slope=float(np.clip(slope,.015,.085))
        lead=past.reg_score.fillna(past.score)
        answers={"rate":(past.ppd,.10),"field_rate":(past.ppd-slope*(past.field.clip(6,83)-xbar),.10),
                 "score":(lead,1.25)}
        power=team_ratings(past,answers,weights,6.,keys)
        now=past[past.season.eq(year)].copy()
        train=now if not now.empty else past
        sample_weights=np.exp2(-(train.groupby("team").tip.transform("max")-train.tip).to_numpy()/(DAY*35))
        tm,nat=shrink_averages(train,["pace",*RATE_FEATURES],sample_weights,3.0)
        mean_pace=float(nat.pace) if nat.pace>0 else 11.4
        last=now.groupby("team").tip.max().to_dict()
        recent=now.groupby("team").size().to_dict()
        defenses=train.rename(columns={"team":"offense_team","opponent":"team"})
        op,nat_d=shrink_averages(defenses,["pass_yards","rush_yards","pass_explosive","rush_explosive","turnover"],sample_weights,4.)
        opp_week=ext[(ext.season==year)&(ext.through_week<week)]
        allowed=[w for w in opp_week.through_week.unique() if previous_days.get((year,w),np.inf)+8*3600 < decision]
        prior_ext=opp_week[opp_week.through_week.isin(allowed)].sort_values("through_week").drop_duplicates("team",keep="last").set_index("team")
        for g in selected.itertuples(index=False):
            away,home=g.away_id,g.home_id
            row={"gid":g.gid,"input_cutoff":decision,"latest_history_tip":float(past.tip.max()),
                 "home_advantage":g.home_advantage,
                 "team_history_away":recent.get(away,0),"team_history_home":recent.get(home,0),
                 "league_pace":mean_pace,"field_slope":slope}
            for side,own,other,site in (("away",away,home,-g.home_advantage),("home",home,away,g.home_advantage)):
                own_means=tm.loc[own] if own in tm.index else nat
                other_means=tm.loc[other] if other in tm.index else nat
                other_allowed=op.loc[other] if other in op.index else nat_d
                def get_mean(item, replacement):
                    x=float(own_means[item])
                    return replacement if not np.isfinite(x) or x==0. and item in ("pace","drive_secs","drive_plays","field","def_starts") else x
                row[f"{side}_pace"]=get_mean("pace",mean_pace)
                row[f"{side}_secs"]=get_mean("drive_secs",152.)
                row[f"{side}_drive_plays"]=get_mean("drive_plays",6.)
                row[f"{side}_pass_share"]=get_mean("pass_share",.45)
                row[f"{side}_turnover"]=get_mean("turnover",.10)
                row[f"{side}_drive_explosive"]=get_mean("drive_explosive",.30)
                row[f"{side}_drive_finish"]=get_mean("drive_finish",.51)
                row[f"{side}_rate"]=power("rate",own,other,site)
                row[f"{side}_score_rating"]=power("score",own,other,site)
                expected_field=get_mean("field",28.)+(float(other_means.def_starts) if other_means.def_starts>0 else 28.)-max(20.,float(nat.field))
                row[f"{side}_expected_field"]=expected_field
                row[f"{side}_field_rate"]=power("field_rate",own,other,site)+slope*(expected_field-xbar if xbar>0 else expected_field-28.)
                row[f"{side}_rest"]=min(21.,(g.tip-last[own])/DAY) if own in last else 7.
                for fieldname in ("pass_yards","rush_yards","pass_explosive","rush_explosive","turnover"):
                    row[f"{side}_match_{fieldname}"]=(own_means[fieldname]+other_allowed[fieldname])/2
                ep_own=prior_ext.loc[own] if own in prior_ext.index else {}
                ep_other=prior_ext.loc[other] if other in prior_ext.index else {}
                row[f"{side}_week_EPA"]=ep_own.get("adj_off_epa",0.)+ep_other.get("adj_def_epa",0.)
                row[f"{side}_week_FEI"]=ep_own.get("fei_off",0.)+ep_other.get("fei_def",0.)
                row[f"{side}_week_special"]=ep_own.get("adj_st_epa",0.)
                row[f"{side}_week_net"]=ep_own.get("adj_net",0.)
                row[f"{side}_weekly_ratings_source"]=bool(len(ep_own) and len(ep_other))
            output.append(row)
    actual=sides[sides.side.eq("home")][["gid","pace"]].rename(columns={"pace":"actual_pace"})
    result=pd.DataFrame(output).merge(actual,on="gid",how="left",validate="one_to_one")
    return result
