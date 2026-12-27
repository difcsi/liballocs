(* Copyright (c) 2011--14,
 *  Stephen Kell        <stephen.kell@cl.cam.ac.uk>
 *
 * and based on logwrites.ml, which is 
 *
 * Copyright (c) 2001-2002, 
 *  George C. Necula    <necula@cs.berkeley.edu>
 *  Scott McPeak        <smcpeak@cs.berkeley.edu>
 *  Wes Weimer          <weimer@cs.berkeley.edu>
 * All rights reserved.
 * 
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions are
 * met:
 *
 * 1. Redistributions of source code must retain the above copyright
 * notice, this list of conditions and the following disclaimer.
 *
 * 2. Redistributions in binary form must reproduce the above copyright
 * notice, this list of conditions and the following disclaimer in the
 * documentation and/or other materials provided with the distribution.
 *
 * 3. The names of the contributors may not be used to endorse or promote
 * products derived from this software without specific prior written
 * permission.
 *
 * THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS
 * IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED
 * TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A
 * PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER
 * OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL,
 * EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
 * PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR
 * PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF
 * LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING
 * NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
 * SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
 *
 *)

open Unix
open List
open Str
open Pretty
open Cil
open Feature
open Cilallocs
module E = Errormsg
module H = Hashtbl

let rec sizeExprHasNoSizeof (e: exp) =
  match e with 
 | SizeOf(t) -> false
 | SizeOfE(ex) -> false
 | SizeOfStr(s) -> false
 | Lval((Mem(ex),o)) -> sizeExprHasNoSizeof ex
 | UnOp(u, e1, t) -> sizeExprHasNoSizeof e1
 | BinOp(b, e1, e2, t) -> (sizeExprHasNoSizeof e1) && (sizeExprHasNoSizeof e2)
 | CastE(_, t, ex) -> sizeExprHasNoSizeof ex
 | AddrOf((Var(v),o)) -> true
 | AddrOf((Mem(ex),o)) -> sizeExprHasNoSizeof ex
 | StartOf((Var(v),o)) -> true
 | StartOf((Mem(ex),o)) -> sizeExprHasNoSizeof ex
 | Const(c) -> true
 | Lval((Var(v),o)) -> true
 | AlignOf(t) -> true
 | AlignOfE(t) -> true
 | _ -> true

type sz = 
    Undet
  | Existing of typsig * bool (* complete? *)
  | Synthetic of typsig list
  | TooComplex (* a size, but not of any one type: too many, or different ones on different paths *)

let complexity_threshold = 100

let dwarfIdlExprFromSynthetic tss ident : string = 
    (* we want to output a dwarfidl expression 
       which defines a new data type 
       comprising a sequence of members
       which are *packed*. The packed thing is the hardest but can be bodged for now. *)
    "structure_type " ^ ident ^ " { " ^ (List.fold_left ( fun s t -> s ^ "member : " ^ (dwarfidlFromSig t) ^ "; " ) "" tss) ^ "};"

(* This many bytes and some more: no longer a whole number of them. *)
let padded maybeTs = match maybeTs with
    Existing(ts, _) -> Existing(ts, false)
  | Synthetic(tss) -> Synthetic(tss @ [TSArray(typeSig charType, None, [])])
  | _ -> maybeTs

(* A struct's flexible array has any extra bytes; and there are no arrays of such structs. *)
let flexibleArrayElement ts (gs : Cil.global list) = match ts with
    TSComp(true, cname, _) ->
        (match (try findStructTypeByName gs cname with Not_found -> voidType) with
            TComp(ci, _) when ci.cfields <> [] ->
                (match typeSig (hd (rev ci.cfields)).ftype with
                    TSArray(tsElem, None, _) -> Some(tsElem)
                  | TSArray(tsElem, Some(bound), _) when compare_cilint bound zero_cilint = 0 -> Some(tsElem)
                  | _ -> None)
          | _ -> None)
  | _ -> None

let rec getSizeExpr (ex: exp) (env : (int * sz) list) (gs : Cil.global list) : sz = 
  debug_print 2 ("Hello from getSizeExpr(" ^ (Pretty.sprint 80 (Pretty.dprintf "%a" d_exp ex)) ^ ") ... ");  flush Stdlib.stderr;
  let isTrailingField fi compinfo = 
    let reverseFields = rev compinfo.cfields
    in
    let head = hd reverseFields
    in
    fi == head
  in
  let arrayElementType ts = match ts with
        TSArray(t, _, _) -> t
      | _ -> failwith "impossible"
  in
  let pointerTargetType ts = match ts with 
        TSPtr(t, _) -> t
      | _ -> failwith "impossible"
  in
  (* does a given lvalue offset, applied to an lvalue host of a given type sig, 
   * yield a *trailing* field, and if so, what is the field's type sig?
   *
   * A trailing field is never an array member. E.g. 
   *      a.i[1] is not a trailing field even if i is a 2-element array.
   * BUT 
   *      &a.i[0]   a.k.a.  &a.i   a.k.a.    a.i
   * might be a trailing field, if i is the last field in the struct. *)
  let rec isTrailingFieldOffsetExpr ts off = 
    debug_print 2 ("Hello from isTrailingFieldOffsetExpr(" ^ (Pretty.sprint 80 (d_typsig () ts)) ^ (Pretty.sprint 80 (d_offset Pretty.nil () off)) ^ ") ");  flush Stdlib.stderr; 
    match off with
      NoOffset -> (debug_print 2 ("... no offset\n");  flush Stdlib.stderr; false)
    | Field(fi, NoOffset) when isTrailingField fi fi.fcomp 
        -> (debug_print 2 ("... trailing field + no offset\n");  flush Stdlib.stderr; true)
    | Field(fi, NoOffset)
        -> (debug_print 2 ("... non-trailing no-offset\n"); flush Stdlib.stderr; false)
    | Index(indexEx, maybeOffset)
        -> (debug_print 2 ("... index\n");  flush Stdlib.stderr; isTrailingFieldOffsetExpr (arrayElementType ts) maybeOffset)
    | Field(fi, someOffset)
        -> (debug_print 2 ("... residual field case\n");  flush Stdlib.stderr; isTrailingFieldOffsetExpr (typeSig fi.ftype) someOffset)

 (*   
    (getConcreteType (typeSig fi.ftype)) = (getConcreteType ts) -> 
        if isTrailingField fi fi.fcomp 
            then (debug_print 2 ("... type-matching trailing field + no offset\n");  flush Pervasives.stderr; Some(TSComp(fi.fcomp.cstruct, fi.fcomp.cname, [])))
            else (debug_print 2 ("... type-matching non-trailing field + no offset\n");  flush Pervasives.stderr; None)
    | Field(fi, Index(indexEx, NoOffset)) when (getConcreteType (typeSig fi.ftype)) = (getConcreteType ts) -> 
        if isTrailingField fi fi.fcomp 
            then (debug_print 2 ("... type-matching trailing indexed field + no offset\n");  flush Pervasives.stderr; Some(TSComp(fi.fcomp.cstruct, fi.fcomp.cname, [])))
            else (debug_print 2 ("... type-matching non-trailing indexed field + no offset\n");  flush Pervasives.stderr; None)
    | Field(fi, someOffset) -> (debug_print 2 ("... non-type-matching field\n");  flush Pervasives.stderr; containingTypeSigForTrailingFieldOffsetExpr (typeSig fi.ftype) someOffset)
    | Index(indexEx, maybeOffset) -> (debug_print 2 ("... index\n");  flush Pervasives.stderr; containingTypeSigForTrailingFieldOffsetExpr (arrayElementType ts) maybeOffset)
    *)
  in
  let containingTypeSigInTrailingFieldOffsetFromNullPtrExpr lv = begin
    debug_print 2 ("Hello from containingTypeSigInTrailingFieldOffsetFromNullPtrExpr(" ^ (Pretty.sprint 80 (Pretty.dprintf "%a" d_lval lv)) ^ ")\n");  flush Stdlib.stderr; 
    match lv with
      (* Does it make sense to have complex expressions when doing 
         an offsetof-based size calculation? e.g.
         
         &((T * )0)->a.b[x].c[y].d?
         
         potentially YES
         if we're padding in a non-toplevel part of the struct.
         The size type of such an expression is T.
         But we want to check that we're padding a tail element.
         
         What does the above expression look like?
         AddrOf(
             Mem( cast-of-nullptr, 
                Field(a-fieldinfo, 
                    Field(b-fieldinfo, 
                        Index(x-exp, 
                            Field(c-fieldinfo, 
                                Index(y-exp, 
                                    Field(d-fieldinfo, 
                                        NoOffset)))))))
       *) 
    (Mem(e), off) -> debug_print 2 ("Saw Mem case\n"); flush Stdlib.stderr; 
        if isStaticallyNullPtr e 
            then (
                debug_print 2 ("Saw statically-null case\n"); 
                flush Stdlib.stderr; 
                let targetTs = pointerTargetType (typeSig (typeOf e))
                in
                if isTrailingFieldOffsetExpr targetTs off 
                    then Some(targetTs)
                    else None
            )
            else (debug_print 2 ("Saw non-statically-null case\n"); flush Stdlib.stderr; None)
   | _ -> None
  end
  in
  let res = match ex with
   |  BinOp(Mult, e1, e2, t) -> begin
         let sz1 = getSizeExpr e1 env gs in
         let sz2 = getSizeExpr e2 env gs in
         match (sz1, sz2) with
             (Undet, Undet) -> Undet
           | (TooComplex, _) -> TooComplex
           | (_, TooComplex) -> TooComplex
           | (Undet, Existing(ts, _)) when flexibleArrayElement ts gs <> None -> Undet
           | (Existing(ts, _), Undet) when flexibleArrayElement ts gs <> None -> Undet
           | (Undet, Synthetic(_)) -> padded sz2
           | (Synthetic(_), Undet) -> padded sz1
           | (Undet, _) -> sz2
           | (_, Undet) -> sz1
           | (_, _)     ->  
                    (* Multiplying two sizeofnesses together is weird. One of
                       them is a count, but which? *)
                    Undet
         end
   |  BinOp(PlusA, e1, e2, t) -> begin
         let sz1 = getSizeExpr e1 env gs in
         let sz2 = getSizeExpr e2 env gs in
         match (sz1, sz2) with
             (Undet, Undet) -> Undet
           | (TooComplex, _) -> TooComplex
           | (_, TooComplex) -> TooComplex
           | (Undet, Existing(ts, _)) when flexibleArrayElement ts gs <> None -> padded sz2
           | (Undet, _) -> Undet (* pre-padding: whatever sz2 is, it's not at the start *)
           | (_, Undet) -> padded sz1 (* character padding *)
           | (Existing(s1, isComplete1), Existing(s2, isComplete2)) ->
                 (* If we're adding Xs to Xs, OR array of Xs to some more sizeof X, the whole
                    expr has sizeofness X *)
                 let decayedS1 = decayArrayInTypesig s1 in 
                 let decayedS2 = decayArrayInTypesig s2 in 
                 if decayedS1 = decayedS2 then Existing(decayedS1, isComplete1 && isComplete2)
                 else 
                    (* GAH. Arrays! we often do 
                           
                           sizeof S + n * sizeof T
                           
                       in which case our last element is a variable-length thing.
                     *)
                    let sum = Synthetic([s1; TSArray(s2, None, [])]) in
                    if isComplete2 then sum else padded sum
           | (Synthetic(l1), Existing(_, _))
               when List.length l1 >= complexity_threshold -> TooComplex
           | (Synthetic(l1), Existing(s2, _)) -> Synthetic(l1 @ [s2])
           | (Existing(_, _), Synthetic(l2))
               when List.length l2 >= complexity_threshold -> TooComplex
           | (Existing(s1, _), Synthetic(l2)) -> Synthetic(s1 :: l2)
           | (Synthetic(l1), Synthetic(l2))
               when List.length l1 + List.length l2 > complexity_threshold ->
                   TooComplex
           | (Synthetic(l1), Synthetic(l2)) -> Synthetic(l1 @ l2)
        end
   |  BinOp(Div, e1, e2, t) ->
         (* We "divide away" sizeofness, e.g. by dividing sizeof (array_of_X) / (sizeof (X)):
            it's a count. Part of a size is no longer that size either. *)
         Undet
   |  BinOp(MinusA, e1, e2, t) -> begin
         (* Subtracting one sizeof from another is like doing offsetof,
          * IFF the sizeofness of the second expr matches a trailing field (singular, for now)
          * in e1. *)
         let sz1 = getSizeExpr e1 env gs in
         let sz2 = getSizeExpr e2 env gs in
         match sz1, sz2 with
                (Existing(ts1, true), Existing(ts2, true)) ->
                    (* Is t2 a suffix of t1? This means t1 must be structured,
                     * and the last field of t1 must "match" t2, where "match"
                     * is equality modulo equivocating on arrays-of-one.
                     * FIXME: we should also support "- 2 * sizeof (long)" for an array long[2],
                     * say, but that gets more complicated. Similarly we should support
                     * dropping the last field from substructs within a struct, but currently
                     * we don't. *)
                    (match ts1 with
                        TSComp(true, cname, attrs) ->
                            let ci = (match 
                                (try findStructTypeByName  gs cname with
                                    Not_found -> failwith "impossible: did not find typesig struct"
                                ) with
                                TComp(ci, attrs) -> ci
                              | _ -> failwith "impossible: struct type is not a struct"
                            )
                            in
                            if ci.cstruct && List.length ci.cfields > 0 then
                                let fi = List.nth ci.cfields (List.length ci.cfields - 1)
                                in
                                let _ = (debug_print 2 ("Hello from field-subtracting (s - f) case in getSizeExpr (s is " ^ (typsigToString ts1) ^ ", f is " ^ (typToString fi.ftype) ^ " )\n");  flush Stdlib.stderr) in
                                let subtractingLastField =
                                    if fi.fbitfield <> None then false
                                    else
                                    (let tsf = Cil.typeSig fi.ftype in
                                     tsMatchModuloSignedness tsf ts2 ||
                                     (match tsf with
                                        TSArray(tsa, Some(bound), _) when bound = cilint_of_int64 Int64.one ->
                                                tsMatchModuloSignedness tsa ts2
                                      | ts -> false)
                                    )
                                in
                                if subtractingLastField then
                                    (* behave like offsetof -- this means we use t1
                                     * but say it's incomplete*)
                                    Existing(ts1, false)
                                else
                                    Undet
                            else Undet
                      | _ -> Undet
                      )
              | _ -> Undet
      end
   |  SizeOf(t) -> Existing(typeSig t, isCompleteType t (* should always be true *)) 
   |  SizeOfE(e) -> Existing(typeSig (typeOf e), isCompleteType (typeOf e) (* should always be true *))
   |  SizeOfStr(s) -> Existing(typeSig charType, true)
   |  Lval(lhost, offset) -> begin
        (* debug_print 2 ("Hello from Lval case in getSizeExpr\n");  flush Pervasives.stderr; *)
        match lhost with 
           Var(v) -> begin
             if v.vglob || offset <> NoOffset then Undet else try 
               let found = assoc v.vid env in 
               (* debug_print 2 ("environment tells us that vid " ^ (string_of_int v.vid) ^ " has a sizeofness\n"); *)
               found 
             with Not_found -> Undet
           end
        |  Mem(_) -> Undet
      end
   | CastE(_, t, e) -> (getSizeExpr e env gs) (* i.e. recurse down e *)
   | AddrOf(lv) -> begin 
        debug_print 2 ("Hello from AddrOf case in getSizeExpr\n");  flush Stdlib.stderr;
        let ts = containingTypeSigInTrailingFieldOffsetFromNullPtrExpr lv 
        in match ts with
            None -> Undet
          | Some(someTs) ->
                (* If we're using offsetof not sizeof,
                 * it means that we're splicing in some extra stuff,
                 * so we can't be making an array of the whole type. So
                 * the effect is like an incomplete type. *)
                Existing(someTs, false)
      end
   | _ -> Undet
   in
   (debug_print 2 " yielded ";
   (match res with
       Existing(ts, isComplete) -> debug_print 2 (
            (if not isComplete then "incomplete " else "") ^ (typsigToString ts) ^ "\n")
         | Synthetic _ ->  debug_print 2 ("something synthetic\n")
         | Undet -> debug_print 2 "don't know\n"
         | TooComplex -> debug_print 2 "something too complex\n"
   );
   flush Stdlib.stderr;
   res
   )

(* FIXME: split this into a "toplevel" that does the HasNoSizeof check,
   and a recursive part which recurses *without* recursively doing the
   HasNoSizeof check. *)
let getSizeExprElseDefault (e: exp) (env : (int * sz) list) (gs : Cil.global list) : sz = 
  (* debug_print 2 ("Hello from getSizeExprElseDefault\n");  flush Pervasives.stderr;  *)
  (* let explicitSizeExpr = getSizeExpr e env in
  match explicitSizeExpr with
    Undet -> Some(typeSig voidType)
  | Existing(t) -> Some(t)
  | Synthetic(ts) -> (* FIXME *) None *)
  getSizeExpr e env gs

(*   |  SizeOf(t) -> Some(Pretty.sprint 80 (d_typsig () (typeSig t)))
   |  SizeOfE(e) -> Some(Pretty.sprint 80 (d_typsig () (typeSig (typeOf e))))
   |  SizeOfStr(s) -> Some(Pretty.sprint 80 (d_typsig () (typeSig charType))) *)

let rec try_match vname pattern =
    try if (search_forward (regexp pattern) (vname) 0) >= 0
        then true
        else false
    with Not_found -> false

let rec warnIfLikelyAllocFn (i: instr) (maybeFunName: string option) (arglist: exp list) = 
 match maybeFunName with 
   Some(funName) -> 
     if try_match funName "[aA][lL][lL][oO][cC]" then begin (* we *might* want to output something *)
       if (length arglist) > 0 then 
       (* Some(f.vname, *)
          if try_match funName "calloc" && (length arglist) > 1
             then (* getSizeExpr (nth arglist 1) *)
             debug_print 2 ("call to function " ^ funName ^ " looks like an allocation, but does not match any in LIBALLOCS_{SUB,}ALLOC_FNS\n")
          else if try_match funName "realloc" && (length arglist) > 1
             then (* getSizeExpr (nth arglist 1) *)
             debug_print 2 ("call to function " ^ funName ^ " looks like an allocation, but does not match any in LIBALLOCS_{SUB,}ALLOC_FNS\n")
             else (* getSizeExpr (nth arglist 0) *)
                debug_print 2 ("call to function " ^ funName ^ " looks like an allocation, but does not match any in LIBALLOCS_{SUB,}ALLOC_FNS\n")
      else () 
    end else (* None *)
      (* (debug_print 2 ("call to function " ^ funName ^ " is not an allocation because of empty arglist\n"); (* None *) *) () (* ) *)
| None -> ()

let matchUserAllocArgs i arglist signature env maybeFunNameToPrint (calledFunctionType : Cil.typ) (gs : Cil.global list) : sz =
 let signatureArgSpec = try (
     let nskip = search_forward (regexp "(.*)") signature 0
     in
     let fragment = (* string_after *) (matched_string signature) (* nskip *)
     in 
     (debug_print 2 ("Info: signature " ^ signature ^ " did contain a function arg spec (" ^ fragment ^ " a.k.a. signature + "^ (string_of_int nskip) ^")\n"); flush Stdlib.stderr);
     fragment
 )
 with Not_found -> (
       (debug_print 0 ("Warning: signature " ^ signature ^ " did not contain an arg spec\n"); flush Stdlib.stderr); 
       ""
 )
 in let sizeArgPos = 
       if string_match (regexp "[^A-Z]*[A-Z]") signatureArgSpec 0 
       then Some((String.length (matched_string signatureArgSpec)) - 1 (* for the bracket*) - 1 (* because we want zero-based *))
       else (debug_print 0 ("Warning: signature " ^ signature ^ " did not contain a capitalized arg spec element\n"); flush Stdlib.stderr; None)
 in match sizeArgPos with
  Some(s) -> 
     if (length arglist) > s then 
       let szEx = 
          (debug_print 2 ("Looking at arg expression number " ^ (string_of_int s) ^ "\n"); flush Stdlib.stderr); 
          getSizeExpr (nth arglist s) env gs
       in 
       match szEx with
         Existing(szType, _) -> (debug_print 2 ("Inferred that we are allocating some number of " ^ (Pretty.sprint 80 (Pretty.dprintf  "\t%a\t" d_typsig szType)) ^ "\n"); flush Stdlib.stderr );
               szEx
       | Undet | TooComplex -> debug_print 1 ("Could not infer what we are allocating\n"); flush Stdlib.stderr; szEx
       | Synthetic(_) -> debug_print 1 ("We are allocating a composite: FIXME print this out\n"); flush Stdlib.stderr; szEx
     else (match maybeFunNameToPrint with 
         Some(fnname) -> 
               ((debug_print 0 ("Warning: signature " ^ signature
               ^ " wrongly predicts allocation function " ^ fnname ^ " will have at least " 
               ^ (string_of_int s) ^ " arguments, where call site it has only " ^ (string_of_int (length arglist)) ^"\n"); 
               flush Stdlib.stderr); Undet)
       | None -> (debug_print 0 ("Warning: spec argument count (" ^ (string_of_int s) ^ ") does not match call-site argument count (" ^ (string_of_int (length arglist)) ^ ")")); Undet)
 | None -> 
      (* If we have no sizearg pos, use the return type of the function: 
         if it is a pointer to non-void, we assume the pointer target type is the allocated type. *)
      match (unrollType calledFunctionType) with
        TFun(returnT, paramTs, isVarArgs, attrs) -> begin
            match typeSig returnT with
            TSBase(TVoid(_)) -> Undet
         |  TSPtr(targetTs, _) -> Existing(targetTs, isCompleteType (
                 match unrollType returnT with
                    TPtr(targetT, _) -> targetT
                  | _ -> failwith "impossible pointer type"
                 )
             )
         |  _ -> Undet (* it returns something else *)
            
        end
      | _ -> raise (Failure "impossible function type")

let explodeString s = 
  let rec expl i l =
    if i < 0 then l else expl (i - 1) (s.[i] :: l) in
  expl (String.length s - 1) []

let parseSignature signature = 
    let matched = string_match (regexp "[^\\(]+") signature 0 
    in 
    let rawName = if matched then matched_string signature else ""
    in
    let friendlyName = if matched then Some(matched_string signature) else None
    in 
    (* skip the bracket if there was one *)
    let argCharsOffset = if matched then 1 + (String.length rawName) else 0
    in
    let argCharsMatched = string_match (regexp "[^\\)]+") signature argCharsOffset
    in
    let rawArgChars = if argCharsMatched then matched_string signature else ""
    in
    let friendlyArgChars = explodeString rawArgChars
    in (friendlyName, friendlyArgChars)
    
let functionNameMatchesSignature fname signature = 
    let (friendlyName, friendlyArgChars) = parseSignature signature
    in
    match friendlyName with 
      Some(s) -> 
        (debug_print 2 ("Info: signature " ^ signature ^ " did contain a function name: " ^ s ^ "\n"); 
        flush Stdlib.stderr; 
        fname = s )
    | None -> (debug_print 2 ("Warning: signature " ^ signature ^ " did not contain a function name\n"); 
        flush Stdlib.stderr; false )

let functionArgCountMatchesSignature arglist signature = 
    let (friendlyName, friendlyArgChars) = parseSignature signature
    in
    debug_print 2 ("Signature " ^ signature ^ " has argcount " ^ (string_of_int (List.length friendlyArgChars)) ^ "\n");
    (List.length arglist) = (List.length friendlyArgChars)

let rec extractUserAllocMatchingSignature i maybeFunName arglist signature env (calledFunctionType : Cil.typ) (gs : Cil.global list) : sz option = 
 (* destruct the signature string *)
 debug_print 2 ("Warning: matching against signature " ^ signature ^ " when argcount is " 
    ^ (string_of_int (List.length arglist)) ^ "\n"); 
 flush Stdlib.stderr;
 match maybeFunName with 
   Some(fname) 
    when functionNameMatchesSignature fname signature 
     && functionArgCountMatchesSignature arglist signature
    -> Some(matchUserAllocArgs i arglist signature env (Some(fname)) calledFunctionType gs)
 | Some(_) ->     (* (debug_print 2 ("Warning: extracted function name " ^ signatureFunction ^ " from signature\n"); *)
                    None 
                  (* ) *)
 | None when functionArgCountMatchesSignature arglist signature -> Some(matchUserAllocArgs i arglist signature env None calledFunctionType gs)
 | None -> None
 (* ) *)

let userAllocFunctions () : string list = 
  let wrappers = try begin 
    (Str.split (regexp "[ \t]+") (Sys.getenv "LIBALLOCS_ALLOC_FNS"))
  end with Not_found -> []
  in
  let suballocs = try begin
    (Str.split (regexp "[ \t]+") (Sys.getenv "LIBALLOCS_SUBALLOC_FNS")) 
  end with Not_found -> []
  in
  let sizeOnlyAllocs = try begin
    (Str.split (regexp "[ \t]+") (Sys.getenv "LIBALLOCS_ALLOCSZ_FNS")) 
  end with Not_found -> []
  in
  wrappers @ suballocs @ sizeOnlyAllocs

(* Return 'None' if none of the candidate alloc fun signatures matches the instr, 
 * or Some(sz) if one did and seemed to be allocating sz (which might still be Undet). *)
let rec getUserAllocExpr (i: instr) (maybeFunName: string option) (arglist: exp list) env candidates (calledFunctionType : Cil.typ) (gs: Cil.global list) : sz option = 
  (* debug_print 2 "Looking for user alloc expr\n"; flush Pervasives.stderr; *)
  try begin
    (* match f.vname with each candidate *) 
    (* debug_print 2 ("Got " ^ (string_of_int (List.length candidates)) ^ "candidate signatures\n"); flush Pervasives.stderr;  *)
    let rec firstMatchingSignature cands = 
      let funNameString = match maybeFunName with Some(s) -> s | None -> "(indirect call)"
      in
      match cands with
        [] -> raise Not_found (* debug_print 2 ("Warning: exhausted candidate signatures in matching function "  ^ funNameString ^ "\n"); None *)
      | s::ss -> begin 
         let extracted = extractUserAllocMatchingSignature i maybeFunName arglist s env calledFunctionType gs
         in match extracted with
             (* None means it didn't match. 
                Some(_) might still be Some(Undet), meaning it matched but we couldn't 
                figure out anything from the size expression. 
                If that happens and it's a direct call, we can return right away.
                If it happens *and* it's an indirect call (i.e. we don't have a function name), 
                we have to try the next candidate, as if it didn't match. *)
         | Some(something) when something != Undet -> Some(something)
         | Some(Undet) when maybeFunName != None -> Some(Undet)
         | _ -> (debug_print 2 ("Warning: signature " ^ s ^ " did not match function " ^ funNameString ^ "; trying other candidates\n");
            firstMatchingSignature ss )
        end
    in 
    firstMatchingSignature candidates
  end with Not_found -> (match maybeFunName with 
     Some(funName) -> (warnIfLikelyAllocFn i maybeFunName arglist; None) 
   | None -> None)

let allAllocFunctions () : string list = 
    ["malloc(Z)p"; "calloc(zZ)p"; "realloc(pZ)p"; "posix_memalign(pzZ)p"; 
        "alloca(Z)p"; "__builtin_alloca(Z)p"] 
        @ (userAllocFunctions ())

(* Work out whether this call is an allocation call. If it is,
   return Some(sz)
   where sz is the data type we inferred was being allocated (might be Undet)
   else None. *)
let rec getAllocExpr (i: instr) (maybeFun: varinfo option) (arglist: exp list) env (calledFunctionType : Cil.typ) (gs : Cil.global list) : sz option = 
  let maybeFunName = match maybeFun with 
    Some(f) -> Some(f.vname)
  | None -> None
  in 
  getUserAllocExpr i maybeFunName arglist env (allAllocFunctions ()) calledFunctionType gs

(* What we do is:
   - an intraprocedural analysis
   - each SSA local is labelled with Maybe sizeExpr
   - initially all labels are None
   - ... except SSAs taking the value of a sizeof operator
   - we then propagate (til a fixed point) as follows:
   -- assignment propagates, along control flow; where paths meet, only what they agree on
   -- multiplication propagates
   -- addition should create/lookup a new type, but just output a warning for now
   -- subtraction?
   -- memory operations: warn if we write a sizeof to memory (see below).
   
   How do we interpret the CIL tree as SSA values?
   -- recall: we have instructions, expressions and statements
   -- expressions are trees, and have no effect
   -- instructions have a single effect (and may contain one or more expressions)
   -- statement have control flow [only].
   
   So we have to
   -- visit whole functions, not instructions
   -- recursively consider expressions
   -- for a single instruction, update an environment of local variables
   -- propagate this environment across control flow sequencing/branching
   -- merge this environment across control flow joins
   ... noting that any stmt may be a join; need to check its preds to see
   
   PROBLEM: helper functions which calculate a sizeof?
   -- we can identify which functions *return* a sizeof
   -- hmm, but what about writing a sizeof into a shared object?
   -- okay -- we can identify which functions *output* a sizeof (i.e write it into non-local storage)

 *)
let sizeofnessToString sz = match sz with
    Existing(ts, isCompl) -> "existing " ^ (Pretty.sprint 80 (d_typsig () ts))
  | Synthetic(tss) -> "synthetic [" ^ (List.fold_left (fun acc -> fun ts -> acc ^ (if acc = "" then "" else "; ") ^ (Pretty.sprint 80 (d_typsig () ts))) "" tss) ^ "]"
  | TooComplex -> "too complex"
  | Undet -> "undet"

let known sz = sz <> Undet && sz <> TooComplex

(* Where two paths meet, a variable keeps only what they agree on. *)
let joinSizes sz1 sz2 = match (sz1, sz2) with
     (_, _) when sz1 = sz2 -> sz1
   | (Existing(ts1, _), Existing(ts2, _)) when ts1 = ts2 -> Existing(ts1, false)
   | _ -> TooComplex

let agreed sizes = fold_left joinSizes (snd (hd sizes)) (map snd sizes)
let agreedEnv env = map (fun (vid, sizes) -> (vid, agreed sizes)) env

(* If an expression's size depends on the path: the variable that brings the difference, and
   the size after each of its assignments. *)
let sizesByPath env (eval : (int * sz) list -> sz) =
   let env' = agreedEnv env in
   fold_left (fun found (vid, sizes) ->
      if found <> None || agreed sizes <> TooComplex then found else
      let sizes = map (fun (n, sz) -> (n, eval ((vid, sz) :: env'))) sizes in
      if agreed sizes = TooComplex && exists (fun (_, sz) -> known sz) sizes then Some(vid, sizes) else None
   ) None env

(* The assignments of a function that give a variable a size, numbered from 1. *)
let numbered : (instr * int) list ref = ref []
let numberOf i = try assq i !numbered with Not_found ->
   let n = length !numbered + 1 in numbered := (i, n) :: !numbered; n

(* The environment maps local variables to sizeofness, after each assignment that may have been
   the last; 0 is any that gives no size. A variable it lacks is Undet, i.e. some number.
   We never map one that is volatile, or whose address is taken: who knows when it changes. *)
let updateEnvForInstr env (i: Cil.instr) (gs : Cil.global list) =
   let forget env lv = match lv with
       (Var(v), _) -> remove_assoc v.vid env
     | _ -> env
   in
   match i with
     Set((Var(v), NoOffset), e, _, _) when not v.vglob && not v.vaddrof && not (hasAttribute "volatile" (typeAttrs v.vtype)) -> begin
       match sizesByPath env (fun env -> getSizeExpr e env gs), getSizeExpr e (agreedEnv env) gs with
           Some(_, sizes), _ -> (v.vid, sizes) :: (remove_assoc v.vid env)
         | None, Undet -> remove_assoc v.vid env
         | None, szness -> (
         debug_print 2 ("found some sizeofness in assignment to: " ^ v.vname ^ " (vid " ^ (string_of_int v.vid) ^ ", sizeofness " ^ (sizeofnessToString szness) ^  ")\n");
         flush Stdlib.stderr;
         (v.vid, [(numberOf i, szness)]) :: (remove_assoc v.vid env))
     end
   | Call(Some(lv), _, _, _, _) -> forget env lv
   | Asm(_, _, outs, _, _, _) -> fold_left (fun env (_, _, lv) -> forget env lv) env outs
   | _ -> env

let updateEnvForStmt env (s: Cil.stmt) (gs : Cil.global list) = match s.skind with
     Instr(is) -> fold_left (fun env i -> updateEnvForInstr env i gs) env is
   | _ -> env

let joinEnvs env1 env2 =
   let union join l1 l2 =
     (map (fun (k, x) -> (k, try join x (assoc k l2) with Not_found -> x)) l1)
     @ (filter (fun (k, _) -> not (mem_assoc k l1)) l2)
   in
   let withAll env others = env @ (map (fun (vid, _) -> (vid, [(0, Undet)]))
       (filter (fun (vid, _) -> not (mem_assoc vid env)) others))
   in
   union (union joinSizes) (withAll env1 env2) (withAll env2 env1)

(* Propagate from each statement to its successors, until nothing changes. Returns
   the environment on entry to each statement, by sid. Joining with what we had can only
   take a variable towards TooComplex, so this terminates. *)
let propagateSizeEnv (f : Cil.fundec) (gs : Cil.global list) : (int, (int * (int * sz) list) list) H.t =
   let entryEnvs = H.create 17 in
   let changed = ref true in
   (match f.sbody.bstmts with [] -> () | s :: _ -> H.replace entryEnvs s.sid []);
   while !changed do
     changed := false;
     iter (fun s -> match H.find_opt entryEnvs s.sid with
         None -> () (* not reached (yet) *)
       | Some env ->
           let exitEnv = updateEnvForStmt env s gs in
           iter (fun (succ : Cil.stmt) ->
             let old = H.find_opt entryEnvs succ.sid in
             let joined = match old with None -> exitEnv | Some o -> joinEnvs o exitEnv in
             if old <> Some joined then (H.replace entryEnvs succ.sid joined; changed := true)
           ) s.succs
     ) f.sallstmts
   done;
   entryEnvs

class dumpAllocsVisitor = fun (fl: Cil.file) -> object(self)
  inherit nopCilVisitor
  
  (* where we will write our alloc data *)
  val outChannel : out_channel option ref = ref None
  
  (* the mapping of local variables to their sizeofness: on entry to
   * each statement, and before the instruction we are visiting *)
  val entryEnvs : (int, (int * (int * sz) list) list) H.t ref = ref (H.create 1)
  val sizeEnv : (int * (int * sz) list) list ref = ref []
  (* copies of allocation calls, for one path each, and their sizeofness there *)
  val copies : (instr * sz) list ref = ref []
  
  (* We build a big string of all our output. *)
  val collectedOutput : string ref = ref ""
  method getCollectedOutput = !collectedOutput
  
  (* the sums allocated on each line, numbered, as we name them after the line *)
  val sums : ((string * typsig list) * int) list ref = ref []

  (* at construction time, open the output file *)
  initializer 
    let allocFileName = fl.fileName ^ ".allocs" in
    outChannel := try begin
         let chan = open_out allocFileName in
         (debug_print 2 ("run initializer, opened " ^ allocFileName ^ "\n");
         Some(chan))
      end 
      with _ ->
        raise (Arg.Bad ("Cannot open file " ^ allocFileName))

  method printAllocFn fileAndLine maybeFunvar allocType mightBeArrayOfThis = 
     (* debug_print 2 ("printing alloc for " ^ fileAndLine ^ ", funvar " ^ funvar.vname ^ "\n"); *)
     let chan = match !outChannel with
      | Some(s) -> s
      | None    -> Stdlib.stderr
     in
     let targetFunc = match maybeFunvar with 
       Some(funvar) -> Pretty.sprint 80 (* I so do not understand Pretty.dprintf *)
         (Pretty.dprintf  "%a" d_lval (Var(funvar), NoOffset))
     | None -> "(indirect)"
     in
     let theString = (fileAndLine ^ "\t" ^ targetFunc ^ "\t" ^ allocType ^ "\t" ^ (if mightBeArrayOfThis then "1" else "0") ^ "\n")
     in
     output_string chan theString; flush chan;
     collectedOutput := !collectedOutput ^ theString

  val currentFunc : fundec ref = ref dummyFunDec

  (* Where the path decides the type of an allocation, keep a number for the last assignment to the
     size variable in a new variable, and test it around a copy of the call for each type.
     Not for indirect calls, as we only guess that they allocate. *)
  method splitAllocs (f: fundec) =
    let gs = fl.globals in
    let rec byType sizes = match sizes with
        [] -> []
      | (_, sz) :: _ ->
          let same, others = partition (fun (_, sz') -> joinSizes sz sz' <> TooComplex) sizes in
          (map fst same, agreed same) :: byType others
    in
    let typesOfCall env i = match i with
        Call(Some(_), Lval(Var(fn), NoOffset), args, _, _) when isFunctionType fn.vtype ->
          (match sizesByPath env (fun env -> match getAllocExpr i (Some(fn)) args env fn.vtype gs with Some(sz) -> sz | None -> Undet) with
              Some(vid, sizes) ->
                let typed, untyped = partition (fun (_, sz) -> known sz) sizes in
                let types = byType typed in
                if length types > 4 then None
                else Some(vid, types @ byType (map (fun (n, _) -> (n, Undet)) untyped))
            | None -> None)
      | _ -> None
    in
    let instrsWithEnvs s = match s.skind, H.find_opt !entryEnvs s.sid with
        Instr(is), Some(env) -> snd (fold_left_map (fun env i -> (updateEnvForInstr env i gs, (env, i))) env is)
      | _ -> []
    in
    let paths = ref [] in
    let need vid = if not (mem_assoc vid !paths) then paths := (vid, makeTempVar f ~name:"__cil_path" intType) :: !paths in
    let rec findNeeded () =
      let n = length !paths in
      iter (fun s -> iter (fun (env, i) -> match i with
          Set((Var(v), NoOffset), e, _, _) when mem_assoc v.vid !paths ->
            (match sizesByPath env (fun env -> getSizeExpr e env gs) with Some(vid, _) -> need vid | None -> ())
        | _ -> (match typesOfCall env i with Some(vid, _) -> need vid | None -> ())
      ) (instrsWithEnvs s)) f.sallstmts;
      if length !paths > n then findNeeded ()
    in
    findNeeded ();
    let path vid = (Var(assoc vid !paths), NoOffset) in
    let setPath l lv e = match lv with
        (Var(v), _) when mem_assoc v.vid !paths -> [Set(path v.vid, e, l, l)]
      | _ -> []
    in
    let split (env, i) = match i, typesOfCall env i with
        Call(lv, fe, args, l, el), Some(vid, types) ->
          let rec test types = mkBlock [match types with
              (ns, sz) :: (_ :: _ as others) ->
                let is n = BinOp(Eq, Lval(path vid), integer n, intType) in
                let isOneOf = fold_left (fun e n -> BinOp(LOr, e, is n, intType)) (is (hd ns)) (tl ns) in
                mkStmt (If(isOneOf, test [(ns, sz)], test others, l, el))
            | _ ->
                let copy = Call(lv, fe, args, l, el) in
                copies := (copy, snd (hd types)) :: !copies; mkStmtOneInstr copy]
          in
          (test types).bstmts
      | _ -> [mkStmt (Instr(i :: (match i with
            Set((Var(v), NoOffset) as lv, e, l, _) ->
              (match sizesByPath env (fun env -> getSizeExpr e env gs) with
                  Some(vid, _) when vid = v.vid || not (mem_assoc v.vid !paths) -> []
                | Some(vid, _) -> setPath l lv (Lval(path vid))
                | None -> setPath l lv (if mem_assoc v.vid (updateEnvForInstr env i gs) then integer (numberOf i) else zero))
          | Call(Some(lv), _, _, l, _) -> setPath l lv zero
          | Asm(_, _, outs, _, _, l) -> concat_map (fun (_, _, lv) -> setPath l lv zero) outs
          | _ -> [])))]
    in
    if !paths <> [] then begin
      iter (fun s -> match instrsWithEnvs s with
          [] -> ()
        | is -> (match compactStmts (concat_map split is) with
              [{ skind = Instr(_) as only; _ }] -> s.skind <- only
            | stmts -> s.skind <- Block(mkBlock stmts))
      ) f.sallstmts;
      let l = f.svar.vdecl in
      f.sbody.bstmts <- mkStmt (Instr(map (fun (_, v) -> Set((Var(v), NoOffset), zero, l, l)) !paths)) :: f.sbody.bstmts;
      Cil.computeCFGInfo f false;
      entryEnvs := propagateSizeEnv f gs
    end

  method vfunc (f: fundec) : fundec visitAction = 
    currentFunc := f;
    Cil.prepareCFG(f);
    Cil.computeCFGInfo f false; 
    numbered := [];
    entryEnvs := propagateSizeEnv f fl.globals;
    self#splitAllocs f;
    (* if this is an allocation function, make it noinline -- this avoids 
     * the (rare) case where an allocation call is inlined. NOTE that -ffunction-sections
     * added by crunchcc is handling a different case, that of *out-of-line* call sites 
     * coming from  the same compilation unit not having a relocation record. *)
    let rec functionNameMatchesAnySignature fname ss =
        match ss with
            [] -> false
          | s :: more -> if functionNameMatchesSignature fname s then true 
                         else functionNameMatchesAnySignature fname more
    in
    (if functionNameMatchesAnySignature f.svar.vname (allAllocFunctions ())
        then (f.svar.vattr <- f.svar.vattr @ [Attr("noinline", [])]; ())
        else ()
    ); 
    (* now we know which locals are sizes, we can visit calls -- in vinstr *)
    DoChildren

  val instrsToLabel = ref []
  method vstmt (outerS: stmt) : stmt visitAction =
      (* We have to be careful. Statements can nest inside other statements,
       * *but* Instr statements cannot nest inside Instr statements.
       * So we use the completion of an Instr statement as a trigger to
       * rewrite the Instr using the labels collected.
       * The vinst needs to pull the current list out of the ref val. *)
      match outerS.skind with
          Instr(outerIs) -> (
              sizeEnv := (try H.find !entryEnvs outerS.sid with Not_found -> []);
              instrsToLabel := []; ChangeDoChildrenPost(outerS, fun s ->
                  match s.skind with Instr(_) ->
                    (* We collected some labels. We need to split the list
                     * into labelled, attribute'd groups. *)
                    instrsToLabel := [];
                    restructureInstrsStatement (fun is ->
                      let rec groupInstrs (revGroupsAcc : (instr list * label option * attribute list) list) 
                                          (curGroup : instr list * label option * attribute list)
                                          (instrs : instr list) =
                          match instrs with
                            (* Okay, no more instrs in this Instr, so return the finished groups *)
                            [] -> List.rev (curGroup :: revGroupsAcc)
                          | x :: more ->
                                (* does "x" need to be made the head of a new group? *)
                                let foundLabel = try Some(List.find (fun (i, attrs) -> i == x) !instrsToLabel)
				with Not_found -> None
                                in match foundLabel with
                                Some(_, attrs) ->
                                    (* okay, flush curGroup to the acc... *)
                                    (* then start a new singleton (bypass the group accumulator *)
                                    let newSingleton = ([x], None, attrs) in
                                    let newRevGroupsAcc = newSingleton :: curGroup :: revGroupsAcc in
                                    groupInstrs newRevGroupsAcc ([], None, []) more
                              | None ->
                                    let (curInstrs, curLabel, curAttrs) = curGroup in
                                    (* no new group needed *)
                                    let newCur = (curInstrs @ [x], curLabel, curAttrs) in
                                    groupInstrs revGroupsAcc newCur more
                      in
                      groupInstrs [] ([], None, []) is
                    ) s;
                    s
                  | _ -> failwith "Instr came back as non-Instr"
              )
         )
      | _ -> DoChildren

  (* Stops calls of different types from being merged, and records in .debugallocs which type
   * the last call before the asm allocates. The operand keeps the asm after its call. For an
   * alloca, monalloca moves it into the asm that stands for the call. *)
  method markAlloc (i: instr) allocType mightBeArrayOfThis (l: location) : instr list =
    let name = allocType ^ (if mightBeArrayOfThis then " 1" else " 0") in
    let asm template inputs = Asm([Attr("volatile", [])], [template], [], inputs, [], l) in
    let comment = asm ("/* alloc " ^ (identFromString name) ^ " */") [] in
    let mark inputs = asm ("661: .pushsection .debugallocs,\"\",@progbits\n.quad 661b\n.asciz \""
        ^ (Str.global_replace (Str.regexp "[{}]") "%\\0" name) ^ "\"\n.popsection")
        inputs
    in
    let markPtr p = mark [(None, "g", Lval p)] in
    (if Sys.getenv_opt "CC_IS_CLANG" <> None then [comment] else []) @ (match i with
        Call(_, Lval(Var({ vname = "alloca" | "__builtin_alloca"; _ }), NoOffset), _, _, _) -> [mark []; i]
      | Call(Some((Var v, NoOffset) as p), _, _, _, _) when not v.vglob -> [i; markPtr p]
      | Call(Some lv, f, args, l, el) ->
          let p = (Var(makeTempVar !currentFunc (typeOfLval lv)), NoOffset) in
          [Call(Some p, f, args, l, el); markPtr p; Set(lv, Lval p, l, el)]
      | _ -> [i; comment])

  method vinst (i: instr) : instr list visitAction = 
    ( debug_print 2 ("considering instruction " ^ (
       match i with 
          Call(_, _, _, l, _) -> "(call) at " ^ l.file ^ ", line: " ^ (string_of_int l.line)
        | Set(_, _, l, _) -> "(assignment) at " ^ l.file ^ ", line: " ^ (string_of_int l.line)
        | Asm(_, _, _, _, _, l) -> "(assembly) at " ^ l.file ^ ", line: " ^ (string_of_int l.line)
        | VarDecl(_, l) -> "(vardecl) at " ^ l.file ^ ", line: " ^ (string_of_int l.line)
      ) ^ "\n"); flush Stdlib.stderr);
      let envBefore = !sizeEnv in
      sizeEnv := updateEnvForInstr envBefore i fl.globals;
      match i with 
      Call(_, funExpr, args, l, _) -> begin
         let handleCall maybeFunvar (functionT : Cil.typ) = begin
          let functionTs = typeSig functionT in
          match functionTs with 
          | TSFun(returnType, optParamList, isVarArgs, attrs) -> begin
            (* Where to write our output? We want the .allocs to be output 
               right alongside the .c file (say) that does the allocation.
              PROBLEM 1: this varies, because we're reading a .i file, i.e.
              preprocessed temporary, that is NOT NECESSARILY IN THE SAME DIRECTORY
              the C file.
              PROBLEM 2: allocs might be in a header file, in which case we
              won't have permission to write the output.
              Our solution:
              - tried: just write to where the .i file goes. This doesn't work because
              e.g. git has ./builtin/bundle.c and ./bundle.c; the allocs for the latter
              overwrite the former.
              - next attempt: we find out which file is the toplevel input, and use that.
              Problem: toplevel input was handled by cilly, our parent process.
              
              
              This makes sense because our allocs data is a per translation unit thing
              (e.g. could conceivably be different for two different compilations
              both including the same header file, so can't write a single ".allocs"
              for that header).
            *)
            (* (debug_print 2 ("processing a function " ^ v.vname ^ "\n"); *)
            let fileAndLine = (abspath l.file) ^ "\t" ^ (string_of_int l.line) ^ "\t" ^ (string_of_int l.line)
            in
            begin
              (* Here we need to identify the size argument and
                 then do either some hacky pattern matching
                 or a recursive function on the expr structure:
                 Sizeof T lets us terminate
                 Sizeof V also lets us terminate
                 Mul where an arg is a Sizeof lets us terminate *)
              let res = match assq_opt i !copies with Some(sz) -> Some(sz)
                | None -> getAllocExpr i maybeFunvar args (agreedEnv envBefore) functionT fl.globals in
              match res with
              | None -> SkipChildren (*this means it's not an allocation function *)
              | Some sz -> begin
                let allocString, isComplete = match sz with
                  Existing(ts, isComplete) when isSinglyIndirectGenericPointerTypesig ts ->
                    ("__uniqtype____EXISTS1___PTR__1", isComplete)
                | Existing(ts, isComplete) ->
                    ((symnameFromSig ts), isComplete)
                | Synthetic([ts1; TSArray(ts2, None, _)])
                    when flexibleArrayElement ts1 fl.globals = Some(ts2) ->
                    ((symnameFromSig ts1), false)
                | Synthetic(tss) ->
                    let n = try assoc (fileAndLine, tss) !sums with Not_found ->
                      let n = length (filter (fun ((line, _), _) -> line = fileAndLine) !sums) in
                      sums := ((fileAndLine, tss), n) :: !sums; n
                    in
                    let idl = dwarfIdlExprFromSynthetic tss (identFromString ("dumpallocs_synthetic_" ^ (trim fileAndLine)
                        ^ (if n = 0 then "" else "_" ^ (string_of_int n))))
                    in (idl, false)
                | Undet | TooComplex -> (* it is an allocation function, but... *)
                    ("__uniqtype____uninterpreted_byte", true)
              in
              instrsToLabel := (i, [Attr("allocstmt", [AStr(allocString)])]) :: !instrsToLabel;
              self#printAllocFn fileAndLine maybeFunvar allocString isComplete;
              ChangeTo (self#markAlloc i allocString isComplete l)
              end
            end (* ) *)
          end
        | _ -> raise(Failure "impossible function type")
        end
        in
        let getCalledFunctionOrFunctionPointerType fexp : Cil.typ * Cil.varinfo option = 
           match fexp with 
             Lval(Var(v), NoOffset) -> (v.vtype, Some(v))
         |   _ -> (typeOf fexp, None)
        in 
        let (functionT, maybeVarinfo) = getCalledFunctionOrFunctionPointerType funExpr
        in
        match unrollType functionT with
          TFun(returnT, paramTs, isVarArgs, attrs) -> handleCall maybeVarinfo functionT
        | TPtr(ft, ptrAttrs) -> handleCall (None) ft
        | _ -> raise (Failure("impossible called function type" ^ (Pretty.sprint 80 (d_type () functionT))))
        
        (* TSPtr(TSFun(returnTs, paramTss, isVarArgs, funAttrs), ptrAttrs) -> handleCall None returnTs paramTss isVarArgs funAttrs
               | _ (* match v.vtype *) -> (debug_print 2 ("skipping call to non-function var " ^ v.vname ^ "\n"); flush Pervasives.stderr; SkipChildren)
             end
        | _ (* match f *) -> (debug_print 2 ("skipping call to non-lvalue at " ^ l.file ^ ":" ^ (string_of_int l.line) ^ "\n"); flush Pervasives.stderr; SkipChildren)
        *)
      end 
    | Set(lv, e, l, _) -> (* (debug_print 2 ("skipping assignment at " ^ l.file ^ ":" ^ (string_of_int l.line) ^ "\n" ); flush Pervasives.stderr; *) SkipChildren (* ) *)
    | Asm(_, _, _, _, _, l) -> (* (debug_print 2 ("skipping assignment at " ^ l.file ^ ":" ^ (string_of_int l.line) ^ "\n" ); *) SkipChildren (* ) *)
    | VarDecl(_, l) -> SkipChildren
   (* ) *)
end (* class dumpAllocsVisitor *)

let addAsm (fl: Cil.file) (contents: string): unit =
   fl.globals <- GAsm (".pushsection .allocs_srcallocs,\"a\",@progbits\n\t.ascii \""
    ^ (Escape.escape_string contents) ^ "\"\n\t.popsection\n", locUnknown) :: fl.globals

let feature : Feature.t = 
  { fd_name = "dumpallocs";
    fd_enabled = false;
    fd_description = "print information about allocation sites";
    fd_extraopt = [];
    fd_doit = 
    (function (f: file) -> 
      let daVisitor = new dumpAllocsVisitor f in
      (* Cfg.computeFileCFG f;
      computeAEs f; *)
      visitCilFileSameGlobals (daVisitor :> cilVisitor) f;
      addAsm f (daVisitor#getCollectedOutput)
    );
    fd_post_check = true;
  } 

let () = Feature.register feature
